import { useEffect, useState } from "react";
import { SprintList } from "./SprintList";

type SprintGoal = {
  id?: string | null;
  title: string;
  description?: string | null;
  owner?: string | null;
  status?: string;
  linked_issues?: number[];
};

type Sprint = {
  sprint_number: number;
  title: string;
  theme?: string | null;
  start_date?: string | null;
  end_date?: string | null;
  status: string;
  capacity_days?: number | null;
  target_points?: number | null;
  goals?: SprintGoal[];
  metadata?: Record<string, any>;
};

export function SprintAdmin({ initialSprint }: { initialSprint?: number | null }) {
  const [sprintNumber, setSprintNumber] = useState<number>(initialSprint ?? 18);
  const [sprint, setSprint] = useState<Sprint | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const [saveMsg, setSaveMsg] = useState("");
  const [currentNumber, setCurrentNumber] = useState<number | null>(null);
  const [maxSprint, setMaxSprint] = useState(0);
  const [listReload, setListReload] = useState(0);

  // Form fields
  const [title, setTitle] = useState("");
  const [theme, setTheme] = useState("");
  const [status, setStatus] = useState("active");
  const [capacityDays, setCapacityDays] = useState("");
  const [targetPoints, setTargetPoints] = useState("");
  const [startDate, setStartDate] = useState("");
  const [endDate, setEndDate] = useState("");
  const [goals, setGoals] = useState<SprintGoal[]>([]);

  const fetchSprint = async (sn: number) => {
    setLoading(true);
    setError("");
    try {
      const res = await fetch(`/api/sprint/${sn}`);
      if (res.status === 404) {
        // Not-yet-created sprint — show the blank form, not an error.
        setSprint({ sprint_number: sn, title: "", status: "planned", goals: [] });
        setTitle("");
        setTheme("");
        setStatus("planned");
        setCapacityDays("");
        setTargetPoints("");
        setStartDate("");
        setEndDate("");
        setGoals([]);
        return;
      }
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data: Sprint = await res.json();
      setSprint(data);
      setTitle(data.title || "");
      setTheme(data.theme || "");
      setStatus(data.status || "active");
      setCapacityDays(data.capacity_days != null ? String(data.capacity_days) : "");
      setTargetPoints(data.target_points != null ? String(data.target_points) : "");
      setStartDate(data.start_date ? data.start_date.slice(0, 10) : "");
      setEndDate(data.end_date ? data.end_date.slice(0, 10) : "");
      setGoals(data.goals || []);
    } catch (e) {
      setError(String(e));
      setSprint(null);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchSprint(sprintNumber);
  }, [sprintNumber]);

  // Cross-tab navigation: the ledger's "✏️ Edit" hands us a sprint number.
  useEffect(() => {
    if (initialSprint != null) setSprintNumber(initialSprint);
  }, [initialSprint]);

  useEffect(() => {
    fetch("/api/sprint/current")
      .then((r) => (r.ok ? r.json() : null))
      .then((cur) => {
        if (cur?.sprint_number) {
          setCurrentNumber(cur.sprint_number);
          if (initialSprint == null) setSprintNumber(cur.sprint_number);
        }
      })
      .catch(() => {});
    fetch("/api/sprints")
      .then((r) => (r.ok ? r.json() : []))
      .then((rows: Sprint[]) => {
        if (rows.length) setMaxSprint(Math.max(...rows.map((s) => s.sprint_number)));
      })
      .catch(() => {});
  }, []);

  const newSprint = () => {
    setSaveMsg("");
    setSprintNumber(maxSprint + 1); // useEffect → 404 → blank form
  };

  const handleSave = async () => {
    setSaving(true);
    setSaveMsg("");
    try {
      const body: any = {
        sprint_number: sprintNumber,
        title,
        theme: theme || null,
        status,
        capacity_days: capacityDays ? parseFloat(capacityDays) : null,
        target_points: targetPoints ? parseInt(targetPoints, 10) : null,
        start_date: startDate ? new Date(startDate).toISOString() : null,
        end_date: endDate ? new Date(endDate).toISOString() : null,
        goals: goals.map((g) => ({
          title: g.title,
          description: g.description || null,
          owner: g.owner || null,
          status: g.status || "planned",
          linked_issues: g.linked_issues || [],
        })),
      };
      const res = await fetch("/api/sprint", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
      const data = await res.json();
      setSaveMsg("Saved successfully.");
      setSprint(data);
      setListReload((v) => v + 1);
    } catch (e) {
      setSaveMsg(`Save failed: ${String(e)}`);
    } finally {
      setSaving(false);
    }
  };

  const addGoal = () => {
    setGoals([...goals, { title: "", description: "", owner: "", status: "planned", linked_issues: [] }]);
  };

  const removeGoal = (idx: number) => {
    setGoals(goals.filter((_, i) => i !== idx));
  };

  const updateGoal = (idx: number, field: keyof SprintGoal, value: any) => {
    const updated = [...goals];
    updated[idx] = { ...updated[idx], [field]: value };
    setGoals(updated);
  };

  return (
    <div className="sprint-admin-container">
      <div className="sprint-header-card">
        <h2 style={{ margin: 0 }}>Sprint Admin — Manual Edit</h2>
        <p className="muted" style={{ margin: "0.3rem 0 0" }}>
          Edit sprint metadata by hand. Changes are saved via POST /api/sprint.
        </p>
      </div>

      <div style={{ display: "flex", gap: "0.5rem", alignItems: "center", margin: "1rem 0" }}>
        <button className="btn-secondary" onClick={newSprint}>+ New sprint</button>
        <label>Sprint #:</label>
        <input
          type="number"
          value={sprintNumber}
          onChange={(e) => setSprintNumber(parseInt(e.target.value) || 18)}
          style={{ width: "80px" }}
        />
        <button className="btn-secondary" onClick={() => fetchSprint(sprintNumber)} disabled={loading}>
          {loading ? "Loading…" : "Load"}
        </button>
      </div>

      <SprintList selected={sprintNumber} currentNumber={currentNumber} onSelect={setSprintNumber} reload={listReload} />

      {error && <div style={{ color: "red", margin: "0.5rem 0" }}>{error}</div>}

      {sprint && (
        <div style={{ display: "grid", gap: "1rem", maxWidth: "800px" }}>
          <div>
            <label style={{ display: "block", fontWeight: "bold", marginBottom: "0.25rem" }}>Title</label>
            <input type="text" value={title} onChange={(e) => setTitle(e.target.value)} style={{ width: "100%" }} />
          </div>

          <div>
            <label style={{ display: "block", fontWeight: "bold", marginBottom: "0.25rem" }}>Theme</label>
            <input type="text" value={theme} onChange={(e) => setTheme(e.target.value)} style={{ width: "100%" }} />
          </div>

          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr 1fr", gap: "1rem" }}>
            <div>
              <label style={{ display: "block", fontWeight: "bold", marginBottom: "0.25rem" }}>Status</label>
              <select value={status} onChange={(e) => setStatus(e.target.value)}>
                <option value="active">active</option>
                <option value="completed">completed</option>
                <option value="planning">planning</option>
                <option value="planned">planned</option>
              </select>
            </div>
            <div>
              <label style={{ display: "block", fontWeight: "bold", marginBottom: "0.25rem" }}>Capacity (days)</label>
              <input type="number" value={capacityDays} onChange={(e) => setCapacityDays(e.target.value)} />
            </div>
            <div>
              <label style={{ display: "block", fontWeight: "bold", marginBottom: "0.25rem" }}>Target Points</label>
              <input type="number" value={targetPoints} onChange={(e) => setTargetPoints(e.target.value)} />
            </div>
          </div>

          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "1rem" }}>
            <div>
              <label style={{ display: "block", fontWeight: "bold", marginBottom: "0.25rem" }}>Start Date</label>
              <input type="date" value={startDate} onChange={(e) => setStartDate(e.target.value)} />
            </div>

            <div>
              <label style={{ display: "block", fontWeight: "bold", marginBottom: "0.25rem" }}>End Date</label>
              <input type="date" value={endDate} onChange={(e) => setEndDate(e.target.value)} />
            </div>
          </div>

          <div>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "0.5rem" }}>
              <label style={{ fontWeight: "bold" }}>Goals</label>
              <button className="btn-secondary" onClick={addGoal} type="button">+ Add Goal</button>
            </div>
            {goals.map((g, idx) => (
              <div key={idx} style={{ border: "1px solid #ccc", padding: "0.75rem", marginBottom: "0.5rem", borderRadius: "4px" }}>
                <div style={{ display: "flex", justifyContent: "space-between", marginBottom: "0.5rem" }}>
                  <b>Goal {idx + 1}</b>
                  <button className="btn-secondary" onClick={() => removeGoal(idx)} type="button" style={{ fontSize: "0.8em" }}>Remove</button>
                </div>
                <input
                  type="text"
                  placeholder="Title"
                  value={g.title}
                  onChange={(e) => updateGoal(idx, "title", e.target.value)}
                  style={{ width: "100%", marginBottom: "0.5rem" }}
                />
                <textarea
                  placeholder="Description"
                  value={g.description || ""}
                  onChange={(e) => updateGoal(idx, "description", e.target.value)}
                  style={{ width: "100%", marginBottom: "0.5rem" }}
                  rows={2}
                />
                <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr 1fr", gap: "0.5rem" }}>
                  <input
                    type="text"
                    placeholder="Owner"
                    value={g.owner || ""}
                    onChange={(e) => updateGoal(idx, "owner", e.target.value)}
                  />
                  <select value={g.status || "planned"} onChange={(e) => updateGoal(idx, "status", e.target.value)}>
                    <option value="planned">planned</option>
                    <option value="in_progress">in_progress</option>
                    <option value="done">done</option>
                  </select>
                  <input
                    type="text"
                    placeholder="Linked issues (comma-separated)"
                    value={(g.linked_issues || []).join(", ")}
                    onChange={(e) => updateGoal(idx, "linked_issues", e.target.value.split(",").map((s) => parseInt(s.trim())).filter((n) => !isNaN(n)))}
                  />
                </div>
              </div>
            ))}
          </div>

          <div style={{ display: "flex", gap: "0.5rem", alignItems: "center" }}>
            <button className="btn-primary" onClick={handleSave} disabled={saving}>
              {saving ? "Saving…" : "Save Sprint"}
            </button>
            {saveMsg && <span className="muted">{saveMsg}</span>}
          </div>
        </div>
      )}
    </div>
  );
}
