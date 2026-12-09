import { useCallback, useEffect, useMemo, useState } from "react";

export type SprintRow = {
  sprint_number: number;
  title: string;
  theme?: string | null;
  status: string;
  start_date?: string | null;
  end_date?: string | null;
  target_points?: number | null;
  goals?: unknown[] | null;
  item_count?: number;
  open_items?: number;
  closed_items?: number;
  open_points?: number;
  closed_points?: number;
  total_points?: number;
};

type SortKey = "sprint_number" | "title" | "status" | "start_date" | "goals" | "item_count" | "pts" | "target_points";

const STATUSES = ["planned", "planning", "active", "completed", "closed"];
const STATUS_RANK: Record<string, number> = { active: 0, planning: 1, planned: 2, completed: 3, closed: 4 };

const fmtDate = (d?: string | null) => (d ? d.slice(0, 10) : "—");

function cmp(a: SprintRow, b: SprintRow, key: SortKey): number {
  const na = (v: number | null | undefined) => v ?? -1;
  const sa = (v: string | null | undefined) => (v ?? "").toLowerCase();
  switch (key) {
    case "sprint_number": return a.sprint_number - b.sprint_number;
    case "title": return sa(a.title).localeCompare(sa(b.title)) || a.sprint_number - b.sprint_number;
    case "status": return (STATUS_RANK[a.status] ?? 9) - (STATUS_RANK[b.status] ?? 9) || b.sprint_number - a.sprint_number;
    case "start_date": return sa(a.start_date).localeCompare(sa(b.start_date)) || b.sprint_number - a.sprint_number;
    case "goals": return na(a.goals?.length) - na(b.goals?.length);
    case "item_count": return na(a.item_count) - na(b.item_count);
    case "pts": return na(a.closed_points) - na(b.closed_points);
    case "target_points": return na(a.target_points) - na(b.target_points);
  }
}

/**
 * Sprint navigator — every sprint as a row with status/window/velocity.
 * Click a row to select it (parent loads that sprint). Click an editable cell
 * (title, theme, status, dates, target) to edit inline — saves via POST /api/sprint
 * upsert; the row flashes green on save, red detail on error (e.g. 409 window rule).
 */
export function SprintList({
  selected,
  currentNumber,
  onSelect,
  reload = 0,
}: {
  selected?: number | null;
  currentNumber?: number | null;
  onSelect: (n: number) => void;
  /** Bump to re-fetch (e.g. after an external save). */
  reload?: number;
}) {
  const [rows, setRows] = useState<SprintRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [saveErr, setSaveErr] = useState("");
  const [savedN, setSavedN] = useState<number | null>(null);

  const [sortKey, setSortKey] = useState<SortKey>("sprint_number");
  const [sortAsc, setSortAsc] = useState(false);
  const [query, setQuery] = useState("");
  const [hideEmpty, setHideEmpty] = useState(false);

  const [editCell, setEditCell] = useState<{ n: number; field: string } | null>(null);

  const refresh = useCallback(() => {
    fetch("/api/sprints")
      .then((r) => {
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        return r.json();
      })
      .then((data: SprintRow[]) => setRows(data))
      .catch((e) => setError(String(e)))
      .finally(() => setLoading(false));
  }, []);

  useEffect(refresh, [refresh, reload]);

  const saveField = async (n: number, field: string, raw: string) => {
    const body: any = { sprint_number: n };
    if (field === "target_points") body[field] = raw === "" ? null : parseInt(raw, 10);
    else if (field === "start_date" || field === "end_date") {
      if (!raw) { setEditCell(null); return; } // can't clear via upsert — no-op
      body[field] = new Date(raw).toISOString();
    } else body[field] = raw;
    setEditCell(null);
    try {
      const res = await fetch("/api/sprint", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
      setSavedN(n);
      setTimeout(() => setSavedN((v) => (v === n ? null : v)), 1500);
      refresh();
    } catch (e) {
      setSaveErr(`sprint ${n} ${field}: ${String(e)}`);
    }
  };

  const sort = (key: SortKey) => {
    if (key === sortKey) setSortAsc((v) => !v);
    else {
      setSortKey(key);
      setSortAsc(key === "status");
    }
  };

  const view = useMemo(() => {
    let v = rows;
    if (hideEmpty) v = v.filter((s) => (s.item_count ?? 0) > 0 || s.sprint_number === selected || s.sprint_number === currentNumber);
    if (query) {
      const q = query.toLowerCase();
      v = v.filter((s) =>
        String(s.sprint_number).includes(q) ||
        (s.title || "").toLowerCase().includes(q) ||
        (s.theme || "").toLowerCase().includes(q));
    }
    return [...v].sort((a, b) => (sortAsc ? cmp(a, b, sortKey) : -cmp(a, b, sortKey)));
  }, [rows, hideEmpty, query, sortKey, sortAsc, selected, currentNumber]);

  if (loading) return <p className="muted">Loading sprints…</p>;
  if (error) return <p style={{ color: "red" }}>{error}</p>;

  const Th = ({ k, label, num }: { k: SortKey; label: string; num?: boolean }) => (
    <th className={num ? "num sortable" : "sortable"} onClick={() => sort(k)}>
      {label}
      {sortKey === k ? (sortAsc ? " ▲" : " ▼") : ""}
    </th>
  );

  const Editable = ({ s, field, kind }: { s: SprintRow; field: string; kind?: "text" | "date" | "number" | "status" }) => {
    const cur =
      field === "title" ? s.title ?? "" :
      field === "theme" ? s.theme ?? "" :
      field === "status" ? s.status :
      field === "target_points" ? (s.target_points != null ? String(s.target_points) : "") :
      (s as any)[field]?.slice(0, 10) ?? "";
    const editing = editCell?.n === s.sprint_number && editCell.field === field;
    if (editing) {
      return kind === "status" ? (
        <select
          autoFocus
          defaultValue={cur}
          onClick={(e) => e.stopPropagation()}
          onChange={(e) => saveField(s.sprint_number, field, e.target.value)}
          onBlur={() => setEditCell(null)}
        >
          {STATUSES.map((st) => <option key={st} value={st}>{st}</option>)}
        </select>
      ) : (
        <input
          autoFocus
          type={kind === "date" ? "date" : kind === "number" ? "number" : "text"}
          defaultValue={cur}
          onClick={(e) => e.stopPropagation()}
          onKeyDown={(e) => {
            if (e.key === "Enter") saveField(s.sprint_number, field, (e.target as HTMLInputElement).value);
            if (e.key === "Escape") setEditCell(null);
          }}
          onBlur={(e) => saveField(s.sprint_number, field, e.target.value)}
          style={{ width: kind === "date" ? "9em" : "100%" }}
        />
      );
    }
    const display =
      field === "start_date" || field === "end_date" ? fmtDate((s as any)[field]) :
      field === "target_points" ? (s.target_points ?? "—") :
      field === "status" ? null :
      cur || <span className="muted">—</span>;
    return (
      <span
        className="cell-edit"
        title="Click to edit"
        onClick={(e) => {
          e.stopPropagation();
          setSaveErr("");
          setEditCell({ n: s.sprint_number, field });
        }}
      >
        {display}
      </span>
    );
  };

  return (
    <div>
      <div className="sprint-list-toolbar">
        <input
          type="text"
          placeholder="Filter title / theme / #…"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          style={{ minWidth: "12em" }}
        />
        <label className="muted" style={{ fontSize: "0.8rem" }}>
          <input type="checkbox" checked={hideEmpty} onChange={(e) => setHideEmpty(e.target.checked)} /> hide empty
        </label>
        <button className="btn-secondary" style={{ padding: "0.1rem 0.5rem", fontSize: "0.8rem" }} onClick={refresh}>
          ⟳ refresh
        </button>
      </div>
      {saveErr && <p style={{ color: "red", margin: "0.3rem 0", fontSize: "0.85rem" }}>{saveErr}</p>}
      <table className="sprint-list-table">
        <thead>
          <tr>
            <Th k="sprint_number" label="#" />
            <Th k="title" label="Title / Theme" />
            <Th k="status" label="Status" />
            <Th k="start_date" label="Window" />
            <Th k="goals" label="Goals" num />
            <Th k="item_count" label="Items" num />
            <Th k="pts" label="Pts done / total" num />
            <Th k="target_points" label="Target" num />
          </tr>
        </thead>
        <tbody>
          {view.map((s) => {
            const cls = [
              s.sprint_number === selected ? "sel" : "",
              s.sprint_number === currentNumber ? "cur" : "",
              s.sprint_number === savedN ? "saved" : "",
            ]
              .filter(Boolean)
              .join(" ");
            return (
              <tr key={s.sprint_number} className={cls} onClick={() => onSelect(s.sprint_number)}>
                <td>
                  {s.sprint_number}
                  {s.sprint_number === currentNumber && <span className="cur-marker"> ●</span>}
                </td>
                <td>
                  <div><Editable s={s} field="title" /></div>
                  <div className="muted sprint-list-theme"><Editable s={s} field="theme" /></div>
                </td>
                <td onClick={(e) => e.stopPropagation()}>
                  {editCell?.n === s.sprint_number && editCell.field === "status" ? (
                    <Editable s={s} field="status" kind="status" />
                  ) : (
                    <span
                      className={`status-pill status-pill-${s.status} cell-edit`}
                      title="Click to edit status"
                      onClick={() => { setSaveErr(""); setEditCell({ n: s.sprint_number, field: "status" }); }}
                    >
                      {s.status}
                    </span>
                  )}
                </td>
                <td className="mono">
                  <Editable s={s} field="start_date" kind="date" /> →{" "}
                  <Editable s={s} field="end_date" kind="date" />
                </td>
                <td className="num">{s.goals?.length || 0}</td>
                <td className="num">
                  {s.closed_items ?? 0}/{s.item_count ?? 0}
                </td>
                <td className="num">
                  {s.closed_points ?? 0}/{s.total_points ?? 0}
                </td>
                <td className="num"><Editable s={s} field="target_points" kind="number" /></td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
