import { Fragment, useEffect, useMemo, useState } from "react";

export type Task = {
  id: string;
  folder: string;
  title: string;
  status: string;
  agent_id: string;
  summary: string;
  workstream?: string;
  workdir?: string;
  branch?: string;
  issue_ref?: string;
  updated_at: string;
};

type Update = {
  operation_id: string;
  agent_id: string;
  status: string;
  summary: string;
  details?: string;
  created_at: string;
};

type StatusFilter = "open" | "active" | "blocked" | "queued" | "done" | "cancelled" | "all";

const STATUS_OPTIONS: { key: StatusFilter; label: string }[] = [
  { key: "open", label: "Open" },
  { key: "active", label: "Active" },
  { key: "blocked", label: "Blocked" },
  { key: "queued", label: "Queued" },
  { key: "done", label: "Done" },
  { key: "cancelled", label: "Cancelled" },
  { key: "all", label: "All" },
];

const STATUS_BADGE_CLASS: Record<string, string> = {
  active: "progress-status-active",
  blocked: "progress-status-blocked",
  queued: "progress-status-queued",
  done: "progress-status-done",
  cancelled: "progress-status-cancelled",
};

export function taskLink(task: Task) {
  return `?task=${encodeURIComponent(task.id)}&folder=${encodeURIComponent(task.folder)}`;
}

function issueHref(ref?: string): string | null {
  if (!ref) return null;
  const trimmed = ref.trim();
  if (/^https?:\/\//i.test(trimmed)) return trimmed;
  const clean = trimmed.replace(/^issue:/i, "");
  const m = clean.match(/^([A-Za-z0-9._-]+\/[A-Za-z0-9._-]+)#(\d+)$/);
  if (m) return `https://github.com/${m[1]}/issues/${m[2]}`;
  return null;
}

function matchesStatus(status: string, filter: StatusFilter): boolean {
  if (filter === "all") return true;
  if (filter === "open") return status !== "done" && status !== "cancelled";
  return status === filter;
}

export function ProgressBoard({
  tasks,
  error,
  loading,
  onRefresh,
  agents,
  onChange,
}: {
  tasks: Task[];
  error: string;
  loading: boolean;
  onRefresh: () => void;
  agents: string[];
  onChange: () => void;
}) {
  const params = new URLSearchParams(window.location.search);
  const initialStatusParam = (params.get("status") || "").toLowerCase() as StatusFilter;
  const validInitialStatus: StatusFilter = STATUS_OPTIONS.some((o) => o.key === initialStatusParam)
    ? initialStatusParam
    : "open";

  const [statusFilter, setStatusFilter] = useState<StatusFilter>(validInitialStatus);
  const [folder, setFolder] = useState(params.get("folder") || "");
  const [stream, setStream] = useState("");
  const [agentFilter, setAgentFilter] = useState("");
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState(params.get("task") || "");

  const [history, setHistory] = useState<Update[]>([]);
  const [historyError, setHistoryError] = useState("");
  const [historyLoading, setHistoryLoading] = useState(false);

  const [actionBusy, setActionBusy] = useState<string>("");
  const [actionError, setActionError] = useState("");

  // Backlog form state
  const [agent, setAgent] = useState("");
  const [title, setTitle] = useState("");
  const [newFolder, setNewFolder] = useState(params.get("folder") || "");
  const [newStream, setNewStream] = useState("");
  const [saveError, setSaveError] = useState("");
  const [saving, setSaving] = useState(false);

  const streams = useMemo(
    () => [...new Set(tasks.map((t) => t.workstream).filter(Boolean) as string[])].sort(),
    [tasks]
  );
  const taskAgents = useMemo(
    () => [...new Set(tasks.map((t) => t.agent_id).filter(Boolean))].sort((a, b) => a.localeCompare(b, "en", { numeric: true })),
    [tasks]
  );

  // If deep-linked to a completed/cancelled task, switch status filter so it's visible
  useEffect(() => {
    if (!selected) return;
    const linked = tasks.find((t) => t.id === selected);
    if (linked && !matchesStatus(linked.status, statusFilter)) {
      setStatusFilter("all");
    }
  }, [selected, tasks]); // eslint-disable-line react-hooks/exhaustive-deps

  // Close expanded task on Escape
  useEffect(() => {
    if (!selected) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") clearSelection();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [selected]);

  // Filter by everything EXCEPT status first, so status pills show accurate contextual counts
  const baseFiltered = useMemo(() => {
    const q = query.trim().toLowerCase();
    const f = folder.trim().toLowerCase();
    return tasks.filter((t) => {
      if (f && !t.folder.toLowerCase().includes(f)) return false;
      if (stream && t.workstream !== stream) return false;
      if (agentFilter && t.agent_id !== agentFilter) return false;
      if (q) {
        const hay = `${t.folder} ${t.title} ${t.summary} ${t.agent_id} ${t.branch || ""} ${t.workstream || ""} ${t.issue_ref || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [tasks, folder, stream, agentFilter, query]);

  const statusCounts = useMemo(() => {
    const counts: Record<StatusFilter, number> = {
      open: 0,
      active: 0,
      blocked: 0,
      queued: 0,
      done: 0,
      cancelled: 0,
      all: baseFiltered.length,
    };
    for (const t of baseFiltered) {
      if (t.status === "active") counts.active += 1;
      else if (t.status === "blocked") counts.blocked += 1;
      else if (t.status === "queued") counts.queued += 1;
      else if (t.status === "done") counts.done += 1;
      else if (t.status === "cancelled") counts.cancelled += 1;
      if (t.status !== "done" && t.status !== "cancelled") counts.open += 1;
    }
    return counts;
  }, [baseFiltered]);

  const visible = useMemo(
    () => baseFiltered.filter((t) => matchesStatus(t.status, statusFilter)),
    [baseFiltered, statusFilter]
  );

  // Only refetch history when `selected` changes or the selected task's `updated_at` changes
  const selectedTask = useMemo(() => tasks.find((t) => t.id === selected), [tasks, selected]);
  const selectedUpdatedAt = selectedTask?.updated_at || "";

  useEffect(() => {
    if (!selected) {
      setHistory([]);
      setHistoryError("");
      setActionError("");
      return;
    }
    let cancelled = false;
    setHistoryLoading(true);
    setHistoryError("");
    fetch(`/api/progress/${encodeURIComponent(selected)}/history`)
      .then(async (r) => {
        if (!r.ok) throw new Error(`History unavailable (${r.status})`);
        return (await r.json()) as Update[];
      })
      .then((rows) => {
        if (!cancelled) setHistory(rows);
      })
      .catch((e) => {
        if (!cancelled) setHistoryError(String(e));
      })
      .finally(() => {
        if (!cancelled) setHistoryLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [selected, selectedUpdatedAt]);

  function clearSelection() {
    setSelected("");
    setActionError("");
    const u = new URL(window.location.href);
    u.searchParams.delete("task");
    window.history.replaceState(null, "", u.pathname + u.search);
  }

  function toggleTask(t: Task) {
    if (selected === t.id) {
      clearSelection();
      return;
    }
    setActionError("");
    setHistory([]);
    setSelected(t.id);
    const u = new URL(window.location.href);
    u.searchParams.set("tab", "tasks");
    u.searchParams.set("task", t.id);
    window.history.replaceState(null, "", u.pathname + u.search);
  }

  async function updateTaskStatus(t: Task, nextStatus: "done" | "cancelled") {
    setActionBusy(nextStatus);
    setActionError("");
    try {
      const response = await fetch("/api/progress", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          folder: t.folder,
          agent_id: t.agent_id,
          task_id: t.id,
          status: nextStatus,
          summary: nextStatus === "done" ? "Marked done from dashboard" : "Cancelled from dashboard",
        }),
      });
      if (!response.ok) {
        const text = await response.text();
        throw new Error(text || `HTTP ${response.status}`);
      }
      onChange();
    } catch (e) {
      setActionError(String(e));
    } finally {
      setActionBusy("");
    }
  }

  async function addBacklog(event: React.FormEvent) {
    event.preventDefault();
    setSaving(true);
    setSaveError("");
    try {
      const response = await fetch("/api/progress", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          folder: newFolder,
          agent_id: agent,
          status: "queued",
          summary: title,
          workstream: newStream || null,
        }),
      });
      if (!response.ok) throw new Error(await response.text());
      setTitle("");
      onChange();
    } catch (e) {
      setSaveError(String(e));
    } finally {
      setSaving(false);
    }
  }

  const hasActiveFilters = Boolean(
    statusFilter !== "open" || folder.trim() || stream || agentFilter || query.trim()
  );

  function resetFilters() {
    setStatusFilter("open");
    setFolder("");
    setStream("");
    setAgentFilter("");
    setQuery("");
  }

  return (
    <section id="progress" style={{ order: 0, gridColumn: "1 / -1" }}>
      <div className="progress-header-row">
        <div>
          <h2>Folder progress &amp; backlog</h2>
          <p className="muted" style={{ margin: 0 }}>
            One current task per folder. Click any folder/task to expand its details and milestone history inline.
          </p>
        </div>
        <button type="button" onClick={onRefresh} disabled={loading} className="btn-secondary">
          {loading ? "Refreshing…" : "↻ Refresh"}
        </button>
      </div>

      {/* Status filter pills */}
      <div className="progress-status-pills" role="group" aria-label="Filter tasks by status">
        {STATUS_OPTIONS.map((opt) => {
          const active = statusFilter === opt.key;
          return (
            <button
              key={opt.key}
              type="button"
              className={`progress-pill ${active ? "active" : ""} ${opt.key !== "open" && opt.key !== "all" ? `pill-${opt.key}` : ""}`}
              onClick={() => setStatusFilter(opt.key)}
            >
              <span>{opt.label}</span>
              <span className="progress-pill-count">{statusCounts[opt.key]}</span>
            </button>
          );
        })}
      </div>

      {/* Search & attribute filters */}
      <div className="progress-filters">
        <label>
          Search
          <input
            type="search"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Title, summary, issue, branch…"
          />
        </label>
        <label>
          Folder
          <input
            value={folder}
            onChange={(e) => setFolder(e.target.value)}
            placeholder="All folders"
          />
        </label>
        <label>
          Workstream
          <select value={stream} onChange={(e) => setStream(e.target.value)}>
            <option value="">All workstreams</option>
            {streams.map((s) => (
              <option key={s} value={s}>
                {s}
              </option>
            ))}
          </select>
        </label>
        <label>
          Agent
          <select value={agentFilter} onChange={(e) => setAgentFilter(e.target.value)}>
            <option value="">All agents</option>
            {taskAgents.map((a) => (
              <option key={a} value={a}>
                {a}
              </option>
            ))}
          </select>
        </label>
        <span className="muted progress-match-count">
          Showing {visible.length} of {tasks.length}
        </span>
        {hasActiveFilters && (
          <button type="button" className="btn-tiny" onClick={resetFilters}>
            Clear filters
          </button>
        )}
      </div>

      {error && <p role="alert">{error}</p>}
      {loading && !tasks.length && <p role="status">Loading progress…</p>}
      {!loading && !error && !visible.length && (
        <div className="empty-state-card">
          <p style={{ margin: 0 }}>
            No tasks match the current filters.{" "}
            {hasActiveFilters ? (
              <button type="button" className="link" onClick={resetFilters}>
                Reset filters
              </button>
            ) : (
              <>
                Add backlog below or use <code>partyline progress start</code> in a working folder.
              </>
            )}
          </p>
        </div>
      )}

      {visible.length > 0 && (
        <div style={{ overflowX: "auto" }}>
          <table className="progress-table">
            <thead>
              <tr>
                <th>Folder / task</th>
                <th>Status</th>
                <th>Workstream</th>
                <th>Agent / branch</th>
                <th>Latest progress</th>
                <th>Updated</th>
              </tr>
            </thead>
            <tbody>
              {visible.map((t) => {
                const isSelected = selected === t.id;
                const ghUrl = issueHref(t.issue_ref);
                const isTerminal = t.status === "done" || t.status === "cancelled";
                return (
                  <Fragment key={t.id}>
                    <tr
                      className={`progress-row ${isSelected ? "progress-row-selected" : ""}`}
                      onClick={() => toggleTask(t)}
                    >
                      <td>
                        <button
                          type="button"
                          className="progress-task-toggle"
                          aria-expanded={isSelected}
                          onClick={(e) => {
                            e.stopPropagation();
                            toggleTask(t);
                          }}
                        >
                          <span className="progress-chevron" aria-hidden="true">
                            {isSelected ? "▾" : "▸"}
                          </span>
                          <span>
                            <strong>{t.folder}</strong>: {t.title}
                          </span>
                        </button>
                        {t.issue_ref && (
                          <div className="muted progress-issue-sub">
                            {ghUrl ? (
                              <a
                                href={ghUrl}
                                target="_blank"
                                rel="noopener noreferrer"
                                onClick={(e) => e.stopPropagation()}
                              >
                                {t.issue_ref}
                              </a>
                            ) : (
                              t.issue_ref
                            )}
                          </div>
                        )}
                      </td>
                      <td>
                        <span className={`progress-status-badge ${STATUS_BADGE_CLASS[t.status] || ""}`}>
                          {t.status}
                        </span>
                      </td>
                      <td>{t.workstream || "—"}</td>
                      <td>
                        {t.agent_id}
                        <div className="muted">{t.branch || "—"}</div>
                      </td>
                      <td className="progress-summary-cell">{t.summary}</td>
                      <td className="progress-time-cell">{new Date(t.updated_at).toLocaleString()}</td>
                    </tr>

                    {isSelected && (
                      <tr className="progress-detail-row">
                        <td colSpan={6}>
                          <div className="progress-detail-panel">
                            <div className="progress-detail-header">
                              <div className="progress-detail-meta">
                                <span className={`progress-status-badge ${STATUS_BADGE_CLASS[t.status] || ""}`}>
                                  {t.status}
                                </span>
                                <span>
                                  <b>Folder:</b> <code>{t.folder}</code>
                                </span>
                                <span>
                                  <b>Agent:</b> <code>{t.agent_id}</code>
                                </span>
                                {t.branch && (
                                  <span>
                                    <b>Branch:</b> <code>{t.branch}</code>
                                  </span>
                                )}
                                {t.workstream && (
                                  <span>
                                    <b>Workstream:</b> {t.workstream}
                                  </span>
                                )}
                                {t.issue_ref && (
                                  <span>
                                    <b>Issue:</b>{" "}
                                    {ghUrl ? (
                                      <a href={ghUrl} target="_blank" rel="noopener noreferrer">
                                        {t.issue_ref}
                                      </a>
                                    ) : (
                                      <code>{t.issue_ref}</code>
                                    )}
                                  </span>
                                )}
                                {t.workdir && (
                                  <span>
                                    <b>Workdir:</b> <code>{t.workdir}</code>
                                  </span>
                                )}
                                <span className="muted">
                                  ID: <code>{t.id.slice(0, 8)}</code>
                                </span>
                              </div>
                              <div className="progress-detail-actions">
                                {!isTerminal && (
                                  <>
                                    <button
                                      type="button"
                                      className="btn-tiny btn-done-action"
                                      disabled={Boolean(actionBusy)}
                                      onClick={() => updateTaskStatus(t, "done")}
                                    >
                                      {actionBusy === "done" ? "Saving…" : "✓ Mark Done"}
                                    </button>
                                    <button
                                      type="button"
                                      className="btn-tiny btn-cancel-action"
                                      disabled={Boolean(actionBusy)}
                                      onClick={() => updateTaskStatus(t, "cancelled")}
                                    >
                                      {actionBusy === "cancelled" ? "Saving…" : "✕ Cancel"}
                                    </button>
                                  </>
                                )}
                                <button type="button" className="btn-tiny" onClick={clearSelection}>
                                  Close
                                </button>
                              </div>
                            </div>

                            {actionError && (
                              <p role="alert" style={{ color: "#dc2626", margin: "0.4rem 0" }}>
                                {actionError}
                              </p>
                            )}

                            <div className="progress-history-section">
                              <h4>Milestone history ({history.length})</h4>
                              {historyLoading && !history.length && <p role="status" className="muted">Loading history…</p>}
                              {historyError && <p role="alert">{historyError}</p>}
                              {!historyLoading && !historyError && !history.length && (
                                <p className="muted">No milestone updates recorded for this task.</p>
                              )}
                              {history.length > 0 && (
                                <ol className="progress-history-list">
                                  {history.map((h, idx) => (
                                    <li key={h.operation_id} className="progress-history-item">
                                      <div className="progress-history-head">
                                        <span className={`progress-status-badge ${STATUS_BADGE_CLASS[h.status] || ""}`}>
                                          {h.status}
                                        </span>
                                        <span className="progress-history-summary">{h.summary}</span>
                                        <span className="muted progress-history-meta">
                                          {h.agent_id} · {new Date(h.created_at).toLocaleString()}
                                        </span>
                                      </div>
                                      {h.details && (
                                        idx === 0 ? (
                                          <pre className="progress-history-details">{h.details}</pre>
                                        ) : (
                                          <details className="progress-history-older">
                                            <summary>Show details</summary>
                                            <pre className="progress-history-details">{h.details}</pre>
                                          </details>
                                        )
                                      )}
                                    </li>
                                  ))}
                                </ol>
                              )}
                            </div>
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
      )}

      <details style={{ marginTop: "1rem" }}>
        <summary style={{ cursor: "pointer", fontWeight: 500 }}>Add to backlog</summary>
        <form onSubmit={addBacklog} className="progress-filters">
          <label>
            Folder
            <input
              required
              value={newFolder}
              onChange={(e) => setNewFolder(e.target.value)}
              placeholder="aura_1"
            />
          </label>
          <label>
            Task
            <input required maxLength={500} value={title} onChange={(e) => setTitle(e.target.value)} />
          </label>
          <label>
            Workstream
            <input value={newStream} onChange={(e) => setNewStream(e.target.value)} />
          </label>
          <label>
            Agent
            <select required value={agent} onChange={(e) => setAgent(e.target.value)}>
              <option value="">Choose registered agent</option>
              {agents.map((a) => (
                <option key={a} value={a}>
                  {a}
                </option>
              ))}
            </select>
          </label>
          <button disabled={saving}>{saving ? "Adding…" : "Add task"}</button>
          {saveError && <p role="alert">{saveError}</p>}
        </form>
      </details>
    </section>
  );
}
