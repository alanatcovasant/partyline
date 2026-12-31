import { useCallback, useEffect, useState } from "react";
import { ProfileSettings } from "./ProfileSettings";
import { Roles } from "./Roles";
import { SprintAdmin } from "./SprintAdmin";
import { PROOF_HEADER, currentSession } from "./passkey";
import { useSender } from "./sender";

type AdminSection = "settings" | "roles" | "seats" | "log" | "sprints";

interface AdminSeat {
  agent_id: string;
  owner: string;
  repo: string;
  display_name: string | null;
  last_heartbeat: string;
  roles: string[];
  claims: { id: string; resource_path: string; reason: string | null }[];
  open_questions: { id: number; question: string }[];
  retired: boolean;
  retired_reason: string | null;
  blocked: boolean;
  blocked_reason: string | null;
}

interface LogEntry {
  id: number;
  action: string;
  role: string | null;
  seat: string;
  reason: string | null;
  detail: string | null;
  state: string;
  decided_by: string | null;
  decided_at: string | null;
  requested_by: string;
}

function proofHeaders(person: string): Record<string, string> {
  const session = currentSession(person);
  return session ? { [PROOF_HEADER]: session } : {};
}

export function AdminPage({
  agents,
  newestMessageId,
  initialSprint,
  initialSection,
}: {
  agents: string[];
  newestMessageId: number;
  initialSprint: number | null;
  initialSection?: AdminSection;
}) {
  const { me, admin } = useSender();
  const [section, setSection] = useState<AdminSection>(initialSection ?? (admin ? "roles" : "settings"));
  const [pendingCount, setPendingCount] = useState(0);

  const [seats, setSeats] = useState<AdminSeat[]>([]);
  const [seatFilter, setSeatFilter] = useState("");
  const [seatState, setSeatState] = useState<"all" | "active" | "retired" | "blocked">("all");
  const [seatMsg, setSeatMsg] = useState("");
  const [seatErr, setSeatErr] = useState("");

  const [logRows, setLogRows] = useState<LogEntry[]>([]);

  useEffect(() => {
    if (!admin && section !== "settings") {
      setSection("settings");
    }
  }, [admin, section]);

  const loadPendingCount = useCallback(() => {
    fetch("/api/roles")
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => {
        if (d && Array.isArray(d.requests)) setPendingCount(d.requests.length);
      })
      .catch(() => {});
  }, []);

  const loadSeats = useCallback(() => {
    const params = new URLSearchParams();
    params.set("include_retired", "true");
    if (seatFilter.trim()) params.set("q", seatFilter.trim());
    if (seatState !== "all") params.set("state", seatState);
    fetch(`/api/admin/seats?${params.toString()}`)
      .then((r) => (r.ok ? r.json() : []))
      .then((rows) => setSeats(Array.isArray(rows) ? rows : []))
      .catch(() => {});
  }, [seatFilter, seatState]);

  const loadLog = useCallback(() => {
    fetch("/api/roles/log?limit=100")
      .then((r) => (r.ok ? r.json() : []))
      .then((rows) => setLogRows(Array.isArray(rows) ? rows : []))
      .catch(() => {});
  }, []);

  useEffect(() => {
    if (!admin) return;
    loadPendingCount();
    if (section === "seats") loadSeats();
    if (section === "log") loadLog();
  }, [admin, section, loadPendingCount, loadSeats, loadLog, newestMessageId]);

  async function seatAction(path: string, method: string, body: object, okText: string) {
    if (!me) {
      setSeatErr("Sign in with an admin passkey first.");
      return;
    }
    setSeatErr("");
    setSeatMsg("");
    const res = await fetch(path, {
      method,
      headers: { "Content-Type": "application/json", ...proofHeaders(me) },
      body: JSON.stringify({ agent_id: me, ...body }),
    });
    if (!res.ok) {
      setSeatErr(await res.text());
      return;
    }
    setSeatMsg(okText);
    loadSeats();
    loadLog();
  }

  return (
    <div aria-label="Admin console">
      <nav className="sub-tabs" aria-label="Admin sections" style={{ marginBottom: "0.75rem", flexWrap: "wrap" }}>
        {admin && (
          <>
            <button type="button" className={section === "roles" ? "active" : ""} onClick={() => setSection("roles")}>
              People &amp; roles{pendingCount > 0 ? ` (${pendingCount})` : ""}
            </button>
            <button type="button" className={section === "seats" ? "active" : ""} onClick={() => setSection("seats")}>
              Seats
            </button>
            <button type="button" className={section === "log" ? "active" : ""} onClick={() => setSection("log")}>
              Change log
            </button>
            <button type="button" className={section === "sprints" ? "active" : ""} onClick={() => setSection("sprints")}>
              Sprint Admin
            </button>
          </>
        )}
        <button type="button" className={section === "settings" ? "active" : ""} onClick={() => setSection("settings")}>
          My settings
        </button>
      </nav>

      {section === "settings" && <ProfileSettings />}

      {admin && section === "roles" && (
        <Roles agents={agents} newestMessageId={newestMessageId} />
      )}

      {admin && section === "sprints" && (
        <SprintAdmin initialSprint={initialSprint} />
      )}

      {admin && section === "seats" && (
        <section aria-label="Seat management">
          <h2>Seats</h2>
          <div className="stream-filter" style={{ flexWrap: "wrap" }}>
            <input
              type="search"
              placeholder="Search seat, display name, owner, or repo..."
              value={seatFilter}
              onChange={(e) => setSeatFilter(e.target.value)}
              aria-label="Search seats"
            />
            <select
              value={seatState}
              onChange={(e) => setSeatState(e.target.value as "all" | "active" | "retired" | "blocked")}
              aria-label="Filter seat state"
            >
              <option value="all">All states</option>
              <option value="active">Active</option>
              <option value="blocked">Blocked</option>
              <option value="retired">Retired</option>
            </select>
            <button type="button" onClick={loadSeats}>Refresh</button>
          </div>
          {seatMsg && <p className="muted" role="status">{seatMsg}</p>}
          {seatErr && <p style={{ color: "#dc2626" }} role="alert">{seatErr}</p>}
          <ul className="pills">
            {seats.map((s) => (
              <li key={s.agent_id} style={{ flexDirection: "column", alignItems: "stretch", gap: "0.35rem" }}>
                <div style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap", alignItems: "center" }}>
                  <strong>{s.agent_id}</strong>
                  {s.display_name && <span className="muted">({s.display_name})</span>}
                  <span className="muted">{s.owner} · {s.repo}</span>
                  {s.roles.map((r) => (
                    <span key={r} className="tag">{r}</span>
                  ))}
                  {s.retired && <span className="tag t-blocked">retired</span>}
                  {s.blocked && <span className="tag t-claim">blocked</span>}
                </div>
                {(s.retired_reason || s.blocked_reason) && (
                  <div className="muted">
                    {s.retired_reason && <>Retired: {s.retired_reason} </>}
                    {s.blocked_reason && <>Blocked: {s.blocked_reason}</>}
                  </div>
                )}
                {s.claims.length > 0 && (
                  <div className="muted">
                    Claims:{" "}
                    {s.claims.map((c) => (
                      <span key={c.id} style={{ marginRight: "0.5rem" }}>
                        <code>{c.resource_path}</code>{" "}
                        <button
                          type="button"
                          onClick={() => {
                            if (window.confirm(`Release claim ${c.resource_path} held by ${s.agent_id}?`)) {
                              seatAction(
                                `/api/admin/seats/${encodeURIComponent(s.agent_id)}/release-claim`,
                                "POST",
                                { claim_id: c.id, reason: "released via admin screen" },
                                `Released ${c.resource_path} from ${s.agent_id}.`
                              );
                            }
                          }}
                        >
                          Release
                        </button>
                      </span>
                    ))}
                  </div>
                )}
                {s.open_questions.length > 0 && (
                  <div className="muted">
                    Open questions: {s.open_questions.map((q) => `#${q.id}`).join(", ")}
                  </div>
                )}
                <div style={{ display: "flex", gap: "0.4rem", flexWrap: "wrap" }}>
                  <button
                    type="button"
                    onClick={() => {
                      const dn = window.prompt(`New display name for ${s.agent_id}:`, s.display_name ?? "");
                      if (dn === null) return;
                      const ow = window.prompt(`Owner for ${s.agent_id}:`, s.owner);
                      if (ow === null) return;
                      seatAction(
                        `/api/admin/seats/${encodeURIComponent(s.agent_id)}`,
                        "PATCH",
                        { display_name: dn, owner: ow, reason: "edited via admin screen" },
                        `Updated ${s.agent_id}.`
                      );
                    }}
                  >
                    Edit
                  </button>
                  {!s.blocked ? (
                    <button
                      type="button"
                      onClick={() => {
                        const reason = window.prompt(`Reason for blocking ${s.agent_id} (prevents posting, claiming, and answering):`);
                        if (!reason) return;
                        seatAction(
                          `/api/admin/seats/${encodeURIComponent(s.agent_id)}/block`,
                          "POST",
                          { reason },
                          `Blocked ${s.agent_id}.`
                        );
                      }}
                    >
                      Block
                    </button>
                  ) : (
                    <button
                      type="button"
                      onClick={() =>
                        seatAction(
                          `/api/admin/seats/${encodeURIComponent(s.agent_id)}/unblock`,
                          "POST",
                          { reason: "unblocked via admin screen" },
                          `Unblocked ${s.agent_id}.`
                        )
                      }
                    >
                      Unblock
                    </button>
                  )}
                  {!s.retired ? (
                    <button
                      type="button"
                      onClick={() => {
                        if (
                          !window.confirm(
                            `Retire ${s.agent_id}? This hides it from lists, refuses addressing it, and releases all of its claims. History is preserved.`
                          )
                        ) {
                          return;
                        }
                        const reason = window.prompt(`Reason for retiring ${s.agent_id}:`, "") ?? "";
                        seatAction(
                          `/api/admin/seats/${encodeURIComponent(s.agent_id)}/retire`,
                          "POST",
                          { reason: reason || "retired via admin screen" },
                          `Retired ${s.agent_id}.`
                        );
                      }}
                    >
                      Retire
                    </button>
                  ) : (
                    <button
                      type="button"
                      onClick={() =>
                        seatAction(
                          `/api/admin/seats/${encodeURIComponent(s.agent_id)}/restore`,
                          "POST",
                          { reason: "restored via admin screen" },
                          `Restored ${s.agent_id}.`
                        )
                      }
                    >
                      Restore
                    </button>
                  )}
                </div>
              </li>
            ))}
          </ul>
        </section>
      )}

      {admin && section === "log" && (
        <section aria-label="Admin change log">
          <h2>Change log</h2>
          <ul className="pills">
            {logRows.map((entry) => (
              <li key={entry.id} style={{ flexWrap: "wrap", gap: "0.4rem" }}>
                <span className="tag">{entry.action}</span>
                <strong>{entry.seat}</strong>
                {entry.role && <span className="muted">({entry.role})</span>}
                <span className="muted">by {entry.decided_by || entry.requested_by}</span>
                {entry.reason && <span className="muted">— {entry.reason}</span>}
                {entry.detail && <code className="muted">{entry.detail}</code>}
                {entry.decided_at && <time>{new Date(entry.decided_at).toLocaleString()}</time>}
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}
