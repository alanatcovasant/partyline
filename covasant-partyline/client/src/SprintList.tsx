import { useEffect, useState } from "react";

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

const fmtDate = (d?: string | null) => (d ? d.slice(0, 10) : "—");

/**
 * Sprint navigator — every sprint as a row with status/window/velocity.
 * Clicking a row selects it via onSelect; the parent view (ledger or admin)
 * loads that sprint. Current sprint row is highlighted.
 */
export function SprintList({
  selected,
  currentNumber,
  onSelect,
}: {
  selected?: number | null;
  currentNumber?: number | null;
  onSelect: (n: number) => void;
}) {
  const [rows, setRows] = useState<SprintRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  useEffect(() => {
    let cancelled = false;
    fetch("/api/sprints")
      .then((r) => {
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        return r.json();
      })
      .then((data: SprintRow[]) => {
        if (!cancelled) setRows(data);
      })
      .catch((e) => {
        if (!cancelled) setError(String(e));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  if (loading) return <p className="muted">Loading sprints…</p>;
  if (error) return <p style={{ color: "red" }}>{error}</p>;

  return (
    <table className="sprint-list-table">
      <thead>
        <tr>
          <th>#</th>
          <th>Title / Theme</th>
          <th>Status</th>
          <th>Window</th>
          <th className="num">Goals</th>
          <th className="num">Items</th>
          <th className="num">Pts done / total</th>
          <th className="num">Target</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((s) => {
          const cls = [
            s.sprint_number === selected ? "sel" : "",
            s.sprint_number === currentNumber ? "cur" : "",
            `status-${s.status}`,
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
                <div>{s.title || <span className="muted">(untitled)</span>}</div>
                {s.theme && <div className="muted sprint-list-theme">{s.theme}</div>}
              </td>
              <td>
                <span className={`status-pill status-pill-${s.status}`}>{s.status}</span>
              </td>
              <td className="mono">
                {fmtDate(s.start_date)} → {s.end_date ? fmtDate(s.end_date) : "∞"}
              </td>
              <td className="num">{s.goals?.length || 0}</td>
              <td className="num">
                {s.closed_items ?? 0}/{s.item_count ?? 0}
              </td>
              <td className="num">
                {s.closed_points ?? 0}/{s.total_points ?? 0}
              </td>
              <td className="num">{s.target_points ?? "—"}</td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}
