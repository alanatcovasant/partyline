import { useCallback, useEffect, useState } from "react";
import { provenFetch } from "./passkey";
import { explainPostFailure, useSender } from "./sender";

type Role = "decision_maker" | "admin";
type Holder = { agent_id: string; roles: Role[]; granted_by: string; granted_at: string; has_key: boolean; person: boolean; passkeys: number };
type RoleChange = {
  id: number; action: "grant" | "revoke" | "set_key" | "reset_passkeys" | "link_github" | "unlink_github"; role: Role | null; seat: string; reason: string | null;
  requested_by: string; requested_at: string; state: string; decided_by: string | null; decided_at: string | null; with_key: boolean; github_login?: string | null;
};
type GithubLogin = { login: string; person: string; linked_by: string; linked_at: string };

const ROLE: Record<Role, string> = { decision_maker: "Decision maker", admin: "Admin" };
const when = (iso?: string | null) => (iso ? new Date(iso).toLocaleString() : "");

export function describe(c: Pick<RoleChange, "action" | "role" | "seat" | "github_login">): string {
  const role = c.role ? ROLE[c.role].toLowerCase() : "";
  if (c.action === "grant") return `Make ${c.seat} ${c.role === "admin" ? "an" : "a"} ${role}`;
  if (c.action === "revoke") return `Take the role ${role} from ${c.seat}`;
  if (c.action === "link_github") return `Link the GitHub login ${c.github_login} to ${c.seat}`;
  if (c.action === "unlink_github") return `Unlink the GitHub login ${c.github_login} from ${c.seat}`;
  return c.action === "set_key" ? `Replace the key of ${c.seat}` : `Forget the passkeys of ${c.seat}`;
}

/** What a seat can prove its role with. Without anything, the role cannot be used yet. */
export function proofOf(h: Pick<Holder, "person" | "passkeys" | "has_key">): string {
  const parts = [h.passkeys > 0 && `${h.passkeys} passkey${h.passkeys > 1 ? "s" : ""}`, h.has_key && "key"].filter(Boolean);
  return parts.join(" and ") || (h.person ? "Sets up a passkey on first use" : "None yet: it runs “partyline role new-key”");
}

/** Who may decide and who may manage that. An admin changes it here; anyone else asks an admin. */
export function Roles({ agents, newestMessageId }: { agents: string[]; newestMessageId: number }) {
  const { from, me, admin, register } = useSender();
  const [holders, setHolders] = useState<Holder[]>([]);
  const [github, setGithub] = useState<GithubLogin[]>([]);
  const [account, setAccount] = useState({ login: "", person: "" });
  const [requests, setRequests] = useState<RoleChange[]>([]);
  const [log, setLog] = useState<RoleChange[]>([]);
  const [form, setForm] = useState<{ seat: string; role: Role; reason: string }>({ seat: "", role: "decision_maker", reason: "" });
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<{ ok: boolean; text: string } | null>(null);
  const name = me ?? from.trim();

  const refresh = useCallback(async () => {
    try {
      const [now, past] = await Promise.all(["/api/roles", "/api/roles/log"].map(async (url) => {
        const r = await fetch(url);
        if (!r.ok) throw new Error(await explainPostFailure(r));
        return r.json();
      }));
      setHolders(now.holders);
      setGithub(now.github);
      setRequests(now.requests);
      setLog(past);
    } catch (e) {
      setNotice({ ok: false, text: `Could not load roles: ${e instanceof Error ? e.message : String(e)}` });
    }
  }, []);
  useEffect(() => {
    const t = setTimeout(refresh, 250);
    return () => clearTimeout(t);
  }, [refresh, newestMessageId]);

  async function send(url: string, body: object, done: string): Promise<boolean> {
    if (busy) return false;
    setBusy(true);
    setNotice(null);
    try {
      if (!admin) await register(); // so the request comes from someone known on the line
      const init = { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ agent_id: name, ...body }) };
      const r = await (admin && me ? provenFetch(me, url, init) : fetch(url, init));
      if (!r.ok) throw new Error(await explainPostFailure(r));
      const change: RoleChange = await r.json();
      setNotice({ ok: true, text: change.state === "open" ? "Asked. An admin has to approve it, so nothing has changed yet." : done });
      return true;
    } catch (e) {
      setNotice({ ok: false, text: e instanceof Error ? e.message : String(e) });
      return false;
    } finally {
      setBusy(false);
      void refresh();
    }
  }

  const change = (body: object, done: string) => send("/api/roles/changes", body, done);
  const decide = (c: RoleChange, approve: boolean) =>
    send(`/api/roles/requests/${c.id}/decide`, { approve }, approve ? `Approved: ${describe(c)}.` : "Denied. Nothing was changed.");

  async function grant(e: React.FormEvent) {
    e.preventDefault();
    const seat = form.seat.trim();
    if (await change({ action: "grant", seat, role: form.role, reason: form.reason.trim() || null }, `${seat} now has the role ${ROLE[form.role].toLowerCase()}.`))
      setForm({ ...form, seat: "", reason: "" });
  }

  async function linkGithub(e: React.FormEvent) {
    e.preventDefault();
    const [github_login, seat] = [account.login.trim(), account.person.trim()];
    if (await change({ action: "link_github", seat, github_login }, `Linked ${github_login} to ${seat}.`)) setAccount({ login: "", person: "" });
  }

  function confirmed(c: { action: "revoke" | "reset_passkeys" | "unlink_github"; seat: string; role?: Role; github_login?: string }) {
    const text = describe({ ...c, role: c.role ?? null });
    if (window.confirm(`${text}?`)) void change(c, `Done: ${text}.`);
  }

  return (
    <section>
      <h2 style={{ margin: 0 }}>🔑 Roles</h2>
      <p className="muted" style={{ margin: "0.25rem 0 0.75rem" }}>
        Decision makers answer questions that need authority. Admins manage these roles.{" "}
        {admin ? "You are an admin; your device confirms your changes." : "You are not an admin, so a change here asks one to approve it."}
      </p>
      {notice && <p role={notice.ok ? "status" : "alert"} className={notice.ok ? "muted" : "compose-error"}>{notice.text}</p>}

      {requests.length > 0 && <h3>Waiting for an admin</h3>}
      {requests.map((c) => (
        <article key={c.id} className="question-card needs-decision" aria-label={describe(c)}>
          <h3>{describe(c)}</h3>
          <div className="question-meta"><span>asked by <b>{c.requested_by}</b></span><span>{when(c.requested_at)}</span><span>#{c.id}</span></div>
          <p>{c.reason || "No reason given."}</p>
          {admin && (
            <div className="question-actions">
              <button type="button" className="btn-primary" disabled={busy} onClick={() => void decide(c, true)}>Approve</button>
              <button type="button" className="btn-sm" disabled={busy} onClick={() => void decide(c, false)}>Deny</button>
            </div>
          )}
        </article>
      ))}

      <h3>Who has a role</h3>
      <div style={{ overflowX: "auto" }}>
        <table className="wf-state-table" style={{ width: "100%" }}>
          <thead><tr><th>Name</th><th>Roles</th><th>Proof</th><th>Granted</th><th /></tr></thead>
          <tbody>
            {holders.map((h) => (
              <tr key={h.agent_id}>
                <td>{h.agent_id}{h.agent_id === me && " (you)"}</td>
                <td>{h.roles.map((r) => ROLE[r]).join(", ")}</td>
                <td>{proofOf(h)}</td>
                <td>{when(h.granted_at)} by {h.granted_by}</td>
                <td>
                  {h.roles.map((r) => (
                    <button key={r} type="button" className="btn-tiny" disabled={busy || !name} aria-label={`Remove ${ROLE[r]} from ${h.agent_id}`}
                            onClick={() => confirmed({ action: "revoke", seat: h.agent_id, role: r })}>Remove {ROLE[r].toLowerCase()}</button>
                  ))}{" "}
                  {h.passkeys > 0 && (
                    <button type="button" className="btn-tiny" disabled={busy || !name}
                            onClick={() => confirmed({ action: "reset_passkeys", seat: h.agent_id })}>Reset passkeys</button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <h3>Give someone a role</h3>
      <form className="question-form" onSubmit={grant}>
        <label>Name <input value={form.seat} onChange={(e) => setForm({ ...form, seat: e.target.value })} required list="role-seats" placeholder="Agent id, or a person's sign-in email" /></label>
        <label>
          Role
          <select value={form.role} onChange={(e) => setForm({ ...form, role: e.target.value as Role })}>
            {(Object.keys(ROLE) as Role[]).map((r) => <option key={r} value={r}>{ROLE[r]}</option>)}
          </select>
        </label>
        <label>Reason <input value={form.reason} onChange={(e) => setForm({ ...form, reason: e.target.value })} maxLength={1000} /></label>
        <button type="submit" className="btn-primary" disabled={busy || !name || !form.seat.trim()}>{admin ? "Give the role" : "Ask an admin"}</button>
        <datalist id="role-seats">{agents.map((a) => <option key={a} value={a} />)}</datalist>
      </form>

      <h3>GitHub accounts</h3>
      <p className="muted">A linked person sees agents' questions about the issues assigned to them. It gives them no role.</p>
      {github.map((g) => (
        <p key={g.login}>
          <b>{g.login}</b> is {g.person} <span className="muted">linked by {g.linked_by}, {when(g.linked_at)}</span>{" "}
          <button type="button" className="btn-tiny" disabled={busy || !name} aria-label={`Unlink ${g.login}`}
                  onClick={() => confirmed({ action: "unlink_github", seat: g.person, github_login: g.login })}>Unlink</button>
        </p>
      ))}
      <form className="question-form" onSubmit={linkGithub}>
        <label>GitHub login <input value={account.login} onChange={(e) => setAccount({ ...account, login: e.target.value })} required /></label>
        <label>Person <input value={account.person} onChange={(e) => setAccount({ ...account, person: e.target.value })} required list="role-seats" placeholder="Their sign-in email" /></label>
        <button type="submit" className="btn-primary" disabled={busy || !name || !account.login.trim() || !account.person.trim()}>{admin ? "Link" : "Ask an admin"}</button>
      </form>

      {log.length > 0 && <h3>Changes</h3>}
      {log.map((c) => (
        <p key={c.id} className="question-reply">
          <b>{describe(c)}</b>: {c.state}{c.decided_by && ` by ${c.decided_by}`} <span className="muted">{when(c.decided_at)}</span>
          {(c.requested_by !== c.decided_by || c.reason) && <><br />Asked by {c.requested_by}{c.reason && `: ${c.reason}`}</>}
        </p>
      ))}
    </section>
  );
}
