import { useEffect, useMemo, useState } from "react";

type StandupEntry = {
  kind: string;
  title?: string | null;
  summary?: string | null;
  issue_ref?: string | null;
  stage?: string | null;
  points?: number | null;
  target?: string | null;
  event_type?: string | null;
  agent_id?: string | null;
  at?: string | null;
};

type StandupPerson = {
  owner: string;
  display_name?: string | null;
  email?: string | null;
  agents: string[];
  completed: StandupEntry[];
  in_flight: StandupEntry[];
  blocked: StandupEntry[];
  waiting_on: StandupEntry[];
  human_note?: string | null;
};

type StandupData = {
  since_hours: number;
  window_mode: "date" | "lookback";
  date?: string | null;
  resolved_owner?: string | null;
  owner_resolution?: string | null;
  available_owners?: string[];
  totals: { people: number; agents: number; shipped_points: number; completed: number; in_flight: number; open_blockers: number; waiting_on: number };
  people: StandupPerson[];
};

const SECTIONS: Array<{ key: "completed" | "in_flight" | "blocked" | "waiting_on"; label: string }> = [
  { key: "completed", label: "Completed" },
  { key: "in_flight", label: "In Flight (current)" },
  { key: "blocked", label: "Blocked" },
  { key: "waiting_on", label: "Waiting On (current)" },
];

export function toStandupMarkdown(data: StandupData): string {
  const t = data.totals;
  const title = data.window_mode === "date" && data.date
    ? `# Daily standup — ${data.date}`
    : `# Daily standup — last ${data.since_hours}h`;
  const lines = [
    title, "",
    `Fleet: ${t.people} people, ${t.agents} agents, ${t.shipped_points} shipped points, ${t.open_blockers} open blockers, ${t.waiting_on} waiting on events.`,
  ];
  for (const person of data.people) {
    lines.push("", `## ${person.owner} (${person.agents.length} agents)`);
    for (const { key, label } of SECTIONS) {
      lines.push(`### ${label}`);
      const entries = person[key];
      if (!entries.length) lines.push("- —");
      for (const e of entries) {
        lines.push(`- [${e.kind}] ${e.title || e.summary || ""}${e.issue_ref ? ` (${e.issue_ref})` : ""}`);
      }
    }
  }
  return lines.join("\n") + "\n";
}

function sinceFridayHours(now = new Date()): number {
  const day = now.getDay(); // Mon=1 ... Fri=5, Sat=6, Sun=0
  const daysBack = day === 1 ? 3 : day === 0 ? 2 : day === 6 ? 1 : 0;
  if (!daysBack) return 24;
  const friday = new Date(now);
  friday.setDate(now.getDate() - daysBack);
  friday.setHours(0, 0, 0, 0);
  return Math.max(1, Math.round((now.getTime() - friday.getTime()) / 3_600_000));
}

function localToday(): string {
  const d = new Date();
  const mm = String(d.getMonth() + 1).padStart(2, "0");
  const dd = String(d.getDate()).padStart(2, "0");
  return `${d.getFullYear()}-${mm}-${dd}`;
}

export function StandupView() {
  const [data, setData] = useState<StandupData | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [mode, setMode] = useState<"day" | "lookback">("day");
  const [day, setDay] = useState(localToday());
  const [windowChoice, setWindowChoice] = useState<"24" | "48" | "friday" | "custom">("24");
  const [customHours, setCustomHours] = useState(72);
  const [ownerChoice, setOwnerChoice] = useState<"auto" | "all" | string>("auto");
  const [viewerEmail, setViewerEmail] = useState("");
  const [copied, setCopied] = useState(false);

  const sinceHours = windowChoice === "friday" ? sinceFridayHours()
    : windowChoice === "custom" ? customHours : Number(windowChoice);

  useEffect(() => {
    fetch("/api/whoami")
      .then((r) => (r.ok ? r.json() : null))
      .then((who) => setViewerEmail(who?.email || who?.user_name || ""))
      .catch(() => {});
  }, []);

  const refresh = async () => {
    setLoading(true);
    setError("");
    try {
      const q = new URLSearchParams();
      if (mode === "day") {
        q.set("date", day);
        q.set("tz_offset_minutes", String(new Date().getTimezoneOffset()));
      } else {
        q.set("since_hours", String(sinceHours));
      }
      if (ownerChoice === "auto") {
        if (viewerEmail) q.set("viewer_email", viewerEmail);
      } else if (ownerChoice !== "all") {
        q.set("owner", ownerChoice);
      }
      const res = await fetch(`/api/standup?${q.toString()}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
      setData(await res.json());
    } catch (e) {
      setError(String(e));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { refresh(); }, [mode, day, sinceHours, ownerChoice, viewerEmail]);

  const owners = useMemo(() => data?.available_owners || [], [data]);

  const copyMarkdown = async () => {
    if (!data) return;
    await navigator.clipboard.writeText(toStandupMarkdown(data));
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  const autoLabel = data?.owner_resolution === "viewer_email" && data?.resolved_owner
    ? `Me (${data.resolved_owner})`
    : viewerEmail
      ? `Auto — no owner mapped for ${viewerEmail}`
      : "Auto (current identity)";

  return (
    <section>
      <div className="section-header-row" style={{ alignItems: "flex-start" }}>
        <div>
          <h2 style={{ margin: 0 }}>Daily Scrum / Standup</h2>
          <p className="muted" style={{ margin: "0.25rem 0 0" }}>
            Per-person rollup from recorded facts. Defaults to you and today; current-state sections are labeled as current.
          </p>
        </div>
        <div style={{ display: "flex", gap: "0.5rem" }}>
          <button type="button" className="btn-secondary" onClick={copyMarkdown} disabled={!data}>
            {copied ? "Copied" : "Copy Markdown for Teams"}
          </button>
          <button type="button" className="btn-primary" onClick={refresh} disabled={loading}>
            {loading ? "Refreshing…" : "Refresh"}
          </button>
        </div>
      </div>

      <div className="progress-filters">
        <label>
          View:{" "}
          <select value={mode} onChange={(e) => setMode(e.target.value as typeof mode)}>
            <option value="day">Calendar day</option>
            <option value="lookback">Rolling window</option>
          </select>
        </label>
        {mode === "day" ? (
          <label>
            Date:{" "}
            <input type="date" value={day} onChange={(e) => setDay(e.target.value || localToday())} />
          </label>
        ) : (
          <>
            <label>
              Window:{" "}
              <select value={windowChoice} onChange={(e) => setWindowChoice(e.target.value as typeof windowChoice)}>
                <option value="24">Last 24h</option>
                <option value="48">Last 48h</option>
                <option value="friday">Since Friday</option>
                <option value="custom">Custom hours</option>
              </select>
            </label>
            {windowChoice === "custom" && (
              <label>
                Hours:{" "}
                <input type="number" min={1} max={720} value={customHours}
                  onChange={(e) => setCustomHours(Math.max(1, Math.min(720, Number(e.target.value) || 1)))} />
              </label>
            )}
          </>
        )}
        <label>
          Person:{" "}
          <select value={ownerChoice} onChange={(e) => setOwnerChoice(e.target.value)}>
            <option value="auto">{autoLabel}</option>
            <option value="all">All people</option>
            {owners.map((o) => <option key={o} value={o}>{o}</option>)}
          </select>
        </label>
        {data && (
          <span className="muted">
            {data.totals.shipped_points} shipped points · {data.totals.open_blockers} open blockers · {data.totals.waiting_on} waiting on events
          </span>
        )}
      </div>

      {error && <p role="alert" style={{ color: "#dc2626" }}>{error}</p>}
      {loading && !data && <p className="muted">Loading standup…</p>}
      {data?.owner_resolution === "viewer_email" && data.resolved_owner && (
        <p className="muted">Showing current identity: <b>{data.resolved_owner}</b></p>
      )}
      {viewerEmail && data && !data.resolved_owner && ownerChoice === "auto" && (
        <p className="muted">No Partyline seat maps <b>{viewerEmail}</b> yet; showing all people. Run <code>partyline setup --owner &lt;github-login&gt; --email {viewerEmail}</code> and re-register a seat.</p>
      )}

      <div className="standup-grid">
        {(data?.people || []).map((person) => (
          <article key={person.owner} className="standup-card">
            <header>
              <b>{person.display_name || person.owner}</b>
              {person.display_name && <span className="muted"> ({person.owner})</span>}
              <span className="muted"> · {person.agents.length} agent{person.agents.length === 1 ? "" : "s"}</span>
            </header>
            {SECTIONS.map(({ key, label }) => (
              <div key={key} className="standup-section">
                <h4>{label} ({person[key].length})</h4>
                {person[key].length === 0 ? <p className="muted" style={{ margin: 0 }}>—</p> : (
                  <ul>
                    {person[key].map((e, i) => (
                      <li key={`${e.kind}-${e.issue_ref || e.title || ""}-${i}`}>
                        <span className="tag">{e.kind}</span>{" "}
                        {e.title || e.summary || e.event_type || ""}
                        {e.issue_ref ? <span className="muted"> ({e.issue_ref})</span> : null}
                        {e.stage ? <span className="muted"> · stage {e.stage}</span> : null}
                        {typeof e.points === "number" && e.points ? <span className="muted"> · {e.points} pts</span> : null}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            ))}
          </article>
        ))}
      </div>
      {data && data.people.length === 0 && <p className="muted">No people match this view.</p>}
    </section>
  );
}
