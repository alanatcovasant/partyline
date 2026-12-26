import { useCallback, useEffect, useRef, useState } from "react";
import { confirmPresence, currentSession, forgetOldKeys, forgetSession, PROOF_HEADER, type Passkey } from "./passkey";
import { QuestionCard } from "./QuestionCard";
import {
  matching, NO_FILTERS, NO_QUESTIONS, parseOptions, questionQuery,
  type Question, type QuestionCounts, type QuestionFilters, type QuestionView,
} from "./questionList";
import { explainPostFailure, samePerson, useSender } from "./sender";

const PAGE = 20;
const EMPTY_ASK = { question: "", detail: "", options: "", recommendation: "", justification: "", recipient: "", issue_ref: "" };
const EMPTY_TEXT: Record<QuestionView, string> = {
  mine: "Nothing is waiting on you.", decisions: "No decisions are waiting.", all: "No questions are waiting for an answer.",
};

async function get<T>(url: string): Promise<T> {
  const r = await fetch(url);
  if (!r.ok) throw new Error(await explainPostFailure(r));
  return r.json();
}

/** Questions on the line: what is still waiting for an answer, and what was decided. */
export function Questions({ agents, newestMessageId }: { agents: string[]; newestMessageId: number }) {
  const { from, setFrom, me, names, setNames, passkeys, setPasskeys, register } = useSender();
  const [filters, setFilters] = useState<QuestionFilters>(NO_FILTERS);
  const [page, setPage] = useState(0);
  const [items, setItems] = useState<Question[]>([]);
  const [counts, setCounts] = useState<QuestionCounts>(NO_QUESTIONS);
  const [waiting, setWaiting] = useState<Record<QuestionView, number>>({ mine: 0, decisions: 0, all: 0 });
  const [deciders, setDeciders] = useState<string[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [asking, setAsking] = useState(false);
  const [linking, setLinking] = useState<string | null>(null);
  const [form, setForm] = useState(EMPTY_ASK);
  const [needsDecision, setNeedsDecision] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<{ ok: boolean; text: string } | null>(null);
  const request = useRef(0);
  const name = me ? samePerson(from, me, names).trim() : from.trim(); // a linked name is the same person
  const isDecider = deciders.includes(name);

  useEffect(forgetOldKeys, []);
  // Nobody to be "for", so the view would silently show everything.
  useEffect(() => {
    if (!name) setFilters((f) => (f.view === "mine" ? { ...f, view: "all" } : f));
  }, [name]);

  const refresh = useCallback(async () => {
    const mine = ++request.current; // a slow, older response must not overwrite a newer one
    try {
      const [list, count, all, forMe, makers] = await Promise.all([
        get<Question[]>(`/api/questions?${questionQuery(filters, name, { limit: PAGE, offset: page * PAGE })}`),
        get<QuestionCounts>(`/api/questions/counts?${questionQuery(filters, name)}`),
        get<QuestionCounts>("/api/questions/counts"),
        name ? get<QuestionCounts>(`/api/questions/counts?${questionQuery({ ...NO_FILTERS, view: "mine" }, name)}`) : NO_QUESTIONS,
        get<string[]>("/api/decision-makers"),
      ]);
      if (mine !== request.current) return;
      setItems(list);
      setCounts(count);
      setWaiting({ mine: forMe.open, decisions: all.needs_decision, all: all.open });
      setDeciders(makers);
      setLoadError("");
      setLoaded(true);
      const lastPage = Math.max(0, Math.ceil(matching(count, filters.state) / PAGE) - 1);
      if (page > lastPage) setPage(lastPage);
    } catch (e) {
      if (mine === request.current) setLoadError(e instanceof Error ? e.message : String(e));
    }
  }, [filters, page, name]);

  // Debounced, so typing in a filter or a burst of messages costs one request.
  useEffect(() => {
    const t = setTimeout(refresh, 250);
    return () => clearTimeout(t);
  }, [refresh, newestMessageId]);

  function filter(change: Partial<QuestionFilters>) {
    setFilters((f) => ({ ...f, ...change }));
    setPage(0);
  }

  /** Send something only this decision maker may do, asking for their passkey when there is no session yet. */
  async function proven(url: string, init: RequestInit): Promise<Response> {
    if (!isDecider || !me || name !== me) return fetch(url, init);
    const attempt = (proof: string) => fetch(url, { ...init, headers: { ...init.headers, [PROOF_HEADER]: proof } });
    const kept = currentSession(me);
    if (kept) {
      const r = await attempt(kept);
      if (r.status !== 403) return r;
      forgetSession(me); // ended on the server, for example because a passkey was removed
    }
    const session = await confirmPresence(me);
    void loadPerson();
    return attempt(session);
  }

  async function loadPerson() {
    const person = await get<{ names: string[]; passkeys: Passkey[] }>("/api/people/me").catch(() => null);
    if (!person) return;
    setNames(person.names);
    setPasskeys(person.passkeys);
  }

  async function post(path: string, body: object, done: string): Promise<boolean> {
    if (busy) return false;
    setBusy(true);
    setNotice(null);
    try {
      await register();
      const init = { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ agent_id: name, ...body }) };
      const r = await (path.endsWith("/answer") ? proven(path, init) : fetch(path, init));
      if (!r.ok) throw new Error(await explainPostFailure(r));
      // Warnings help someone who asks; after an answer they would only be about the asker being away.
      const warnings: string[] = path === "/api/questions" ? (await r.json()).warnings ?? [] : [];
      setNotice({ ok: true, text: [done, ...warnings].join(" · ") });
      return true;
    } catch (e) {
      setNotice({ ok: false, text: e instanceof Error ? e.message : String(e) });
      return false;
    } finally {
      setBusy(false);
      void refresh();
    }
  }

  /** Link or unlink another name of the signed-in person. */
  async function changeName(method: "POST" | "DELETE", other: string) {
    if (busy) return;
    setBusy(true);
    setNotice(null);
    try {
      const url = "/api/people/me/names";
      const r = await proven(method === "DELETE" ? `${url}?name=${encodeURIComponent(other)}` : url,
        { method, headers: { "Content-Type": "application/json" }, body: method === "POST" ? JSON.stringify({ name: other }) : undefined });
      if (!r.ok) throw new Error(await explainPostFailure(r));
      const person = await r.json();
      setNames(person.names);
      setFrom(person.person);
      setLinking(null);
      setNotice({ ok: true, text: method === "POST" ? `${other} is now you.` : `${other} is no longer linked to you.` });
    } catch (e) {
      setNotice({ ok: false, text: e instanceof Error ? e.message : String(e) });
    } finally {
      setBusy(false);
      void refresh();
    }
  }

  /** Set up one more passkey, or forget one. */
  async function changePasskey(gone?: Passkey) {
    if (busy || !me) return;
    if (gone && !window.confirm(`Remove the passkey "${gone.label}"? You confirm with another one next time, or set one up again.`)) return;
    setBusy(true);
    setNotice(null);
    try {
      if (gone) {
        const r = await proven(`/api/passkeys?id=${encodeURIComponent(gone.id)}`, { method: "DELETE" });
        if (!r.ok) throw new Error(await explainPostFailure(r));
        forgetSession(me);
      } else {
        if (!currentSession(me)) await confirmPresence(me);
        await confirmPresence(me, true);
      }
      await loadPerson();
      setNotice({ ok: true, text: gone ? "Passkey removed." : "Passkey added." });
    } catch (e) {
      setNotice({ ok: false, text: e instanceof Error ? e.message : String(e) });
    } finally {
      setBusy(false);
    }
  }

  const options = parseOptions(form.options);

  async function ask(e: React.FormEvent) {
    e.preventDefault();
    const text = Object.fromEntries(Object.entries(form).map(([k, v]) => [k, v.trim() || null]));
    if (await post("/api/questions", { ...text, options, needs_decision: needsDecision }, "Asked.")) {
      setForm(EMPTY_ASK);
      setNeedsDecision(false);
      setAsking(false);
    }
  }

  const total = matching(counts, filters.state);
  const pages = Math.max(1, Math.ceil(total / PAGE));
  const narrowed = filters.state !== "open" || !!filters.askedBy.trim() || !!filters.search.trim();
  const set = (key: keyof typeof EMPTY_ASK) => ({
    value: form[key],
    onChange: (e: { target: { value: string } }) => setForm({ ...form, [key]: e.target.value }),
  });
  const view = (id: QuestionView, label: string) => (
    <button type="button" className={`btn-sm ${filters.view === id ? "active" : ""}`} aria-pressed={filters.view === id}
            disabled={id === "mine" && !name} title={id === "mine" && !name ? "Fill in “You are” first" : undefined}
            onClick={() => filter({ view: id })}>
      {label} ({waiting[id]})
    </button>
  );

  return (
    <section>
      <div className="section-header-row">
        <div>
          <h2 style={{ margin: 0 }}>❓ Questions</h2>
          <p className="muted" style={{ margin: "0.25rem 0 0" }}>
            Choose an option and send it: that closes the question and tells whoever asked.
          </p>
        </div>
        <button type="button" className="btn-primary" onClick={() => setAsking(!asking)} aria-expanded={asking}>
          {asking ? "Cancel" : "Ask a question"}
        </button>
      </div>

      <div className="progress-filters">
        <label>
          You are{" "}
          <input value={from} onChange={(e) => setFrom(e.target.value)} placeholder="e.g. human_alan" list="question-people" />
        </label>
        {me && me !== from && (
          <button type="button" className="btn-tiny" onClick={() => setFrom(me)}>Use {me}</button>
        )}
      </div>

      {me && name === me && (
        <div className="question-meta">
          {names.length > 0 && <span>Also you:</span>}
          {names.map((n) => (
            <span key={n}>
              {n}{" "}
              <button type="button" className="btn-tiny" disabled={busy} aria-label={`Unlink ${n}`} title="Not me any more"
                      onClick={() => void changeName("DELETE", n)}>✕</button>
            </span>
          ))}
          {linking === null ? (
            <button type="button" className="btn-tiny" onClick={() => setLinking("")}>Link another of my names</button>
          ) : (
            <form className="question-actions" style={{ margin: 0 }}
                  onSubmit={(e) => { e.preventDefault(); void changeName("POST", linking.trim()); }}>
              <input aria-label="Another of my names" value={linking} onChange={(e) => setLinking(e.target.value)}
                     placeholder="e.g. human_alan" list="question-people" autoFocus />
              <button type="submit" className="btn-tiny" disabled={busy || !linking.trim()}>Link</button>
              <button type="button" className="btn-tiny" onClick={() => setLinking(null)}>Cancel</button>
            </form>
          )}
        </div>
      )}

      {me && name === me && isDecider && passkeys.length > 0 && (
        <div className="question-meta">
          <span>Your passkeys:</span>
          {passkeys.map((k) => (
            <span key={k.id} title={k.last_used_at ? `last used ${new Date(k.last_used_at).toLocaleString()}` : undefined}>
              {k.label}, added {new Date(k.created_at).toLocaleString()}{" "}
              <button type="button" className="btn-tiny" disabled={busy} aria-label={`Remove passkey ${k.label}`}
                      onClick={() => void changePasskey(k)}>✕</button>
            </span>
          ))}
          <button type="button" className="btn-tiny" disabled={busy} onClick={() => void changePasskey()}>Add a passkey</button>
        </div>
      )}

      {asking && (
        <form className="question-form" onSubmit={ask}>
          <label>Question <input {...set("question")} required maxLength={1000} /></label>
          <label>
            Context
            <textarea {...set("detail")} required rows={3} maxLength={20000} placeholder="What someone without your history needs to know to choose" />
          </label>
          <label>
            Options, one per line (2 to 6)
            <textarea {...set("options")} required rows={3} />
          </label>
          <label>
            Which do you recommend?
            <select {...set("recommendation")} required>
              <option value="">Choose one</option>
              {[...new Set(options)].map((o) => <option key={o} value={o}>{o}</option>)}
            </select>
          </label>
          <label>Why? <input {...set("justification")} required maxLength={4000} /></label>
          <label className="inline">
            <input type="checkbox" checked={needsDecision} onChange={(e) => setNeedsDecision(e.target.checked)} />
            Needs a decision maker
          </label>
          <label>
            Who should answer
            <input {...set("recipient")} list="question-people"
                   placeholder={needsDecision ? "Leave empty to ask every decision maker" : "Leave empty to ask everyone"} />
          </label>
          <label>Issue <input {...set("issue_ref")} placeholder="owner/repo#123" /></label>
          <button type="submit" className="btn-primary" disabled={busy || !name}>{busy ? "Asking…" : "Ask"}</button>
        </form>
      )}

      <div className="question-views" role="group" aria-label="Show">
        {view("mine", "For me")}
        {view("decisions", "Needs a decision")}
        {view("all", "All open")}
      </div>
      <div className="progress-filters">
        <label>
          Status{" "}
          <select value={filters.state} onChange={(e) => filter({ state: e.target.value as QuestionFilters["state"] })}>
            <option value="open">Open ({counts.open})</option>
            <option value="answered">Answered ({counts.answered})</option>
            <option value="withdrawn">Withdrawn ({counts.withdrawn})</option>
            <option value="all">All ({matching(counts, "all")})</option>
          </select>
        </label>
        <label>
          Asked by{" "}
          <input value={filters.askedBy} onChange={(e) => filter({ askedBy: e.target.value })} placeholder="agent id" list="question-people" />
        </label>
        <label>
          Search{" "}
          <input type="search" value={filters.search} onChange={(e) => filter({ search: e.target.value })} placeholder="text, issue or repo" />
        </label>
        {narrowed && (
          <button type="button" className="btn-tiny" onClick={() => filter({ ...NO_FILTERS, view: filters.view })}>Clear filters</button>
        )}
        <datalist id="question-people">{[...new Set([...deciders, ...agents])].map((a) => <option key={a} value={a} />)}</datalist>
      </div>

      {notice && <p role={notice.ok ? "status" : "alert"} className={notice.ok ? "muted" : "compose-error"}>{notice.text}</p>}
      {loadError && <p role="alert" className="compose-error">Could not load questions: {loadError}</p>}

      {loaded && !items.length && (
        <div className="empty-state-card">
          <p className="muted">{narrowed ? "No questions match these filters." : EMPTY_TEXT[filters.view]}</p>
        </div>
      )}
      {items.map((q) => (
        <QuestionCard key={q.id} q={q} me={name} person={me} deciders={deciders} confirmed={!!me && !!currentSession(me)} busy={busy} post={post} />
      ))}

      {pages > 1 && (
        <div className="pager">
          <button type="button" onClick={() => setPage(page - 1)} disabled={page === 0}>← Prev</button>
          <span className="muted">Page {page + 1} of {pages} ({total} questions)</span>
          <button type="button" onClick={() => setPage(page + 1)} disabled={page >= pages - 1}>Next →</button>
        </div>
      )}
    </section>
  );
}
