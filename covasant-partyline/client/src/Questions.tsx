import { Fragment, useCallback, useEffect, useRef, useState } from "react";
import {
  matching, NO_QUESTIONS, questionQuery, waitingOn,
  type Question, type QuestionCounts, type QuestionFilters,
} from "./questionList";
import { explainPostFailure, useSender } from "./sender";

const PAGE = 25;
const EMPTY_ASK = { question: "", detail: "", recommendation: "", justification: "", recipient: "", issue_ref: "" };
const STATE_TAG: Record<Question["state"], string> = { open: "t-blocked", answered: "t-done", withdrawn: "" };

type Reply = { id: number; agent_id: string; summary?: string | null; payload?: string | null; created_at: string };

const when = (iso?: string | null) => (iso ? new Date(iso).toLocaleString() : "");

/** Questions on the line: what is still waiting for an answer, and what was decided. */
export function Questions({ agents, newestMessageId }: { agents: string[]; newestMessageId: number }) {
  const { from, setFrom, me, register } = useSender();
  const [filters, setFilters] = useState<QuestionFilters>({ state: "open", waitingOn: "", search: "" });
  const [page, setPage] = useState(0);
  const [items, setItems] = useState<Question[]>([]);
  const [counts, setCounts] = useState<QuestionCounts>(NO_QUESTIONS);
  const [loaded, setLoaded] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [openId, setOpenId] = useState<number | null>(null);
  const [replies, setReplies] = useState<Reply[]>([]);
  const [draft, setDraft] = useState("");
  const [asking, setAsking] = useState(false);
  const [form, setForm] = useState(EMPTY_ASK);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<{ ok: boolean; text: string } | null>(null);
  const request = useRef(0);

  const refresh = useCallback(async () => {
    const mine = ++request.current; // a slow, older response must not overwrite a newer one
    try {
      const [list, count] = await Promise.all(
        [`/api/questions?${questionQuery(filters, { limit: PAGE, offset: page * PAGE })}`,
         `/api/questions/counts?${questionQuery(filters)}`].map(async (url) => {
          const r = await fetch(url);
          if (!r.ok) throw new Error(await explainPostFailure(r));
          return r.json();
        }),
      );
      if (mine !== request.current) return;
      setItems(list);
      setCounts(count);
      setLoadError("");
      setLoaded(true);
      const lastPage = Math.max(0, Math.ceil(matching(count, filters.state) / PAGE) - 1);
      if (page > lastPage) setPage(lastPage);
    } catch (e) {
      if (mine === request.current) setLoadError(String(e));
    }
  }, [filters, page]);

  // Debounced, so typing in a filter or a burst of messages costs one request.
  useEffect(() => {
    const t = setTimeout(refresh, 250);
    return () => clearTimeout(t);
  }, [refresh, newestMessageId]);

  const selected = items.find((x) => x.id === openId);
  const thread = selected?.reply_count ? selected.conversation_id : null;
  useEffect(() => {
    setReplies([]);
    if (!thread || !selected) return;
    let cancelled = false;
    fetch(`/api/conversations/${thread}`)
      .then((r) => (r.ok ? r.json() : []))
      .then((rows: Reply[]) => {
        if (!cancelled) setReplies(rows.filter((m) => m.id > selected.id && m.id !== selected.answer_message_id));
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [thread, selected?.id, selected?.reply_count, selected?.answer_message_id]);

  function filter(change: Partial<QuestionFilters>) {
    setFilters((f) => ({ ...f, ...change }));
    setPage(0);
  }

  function toggle(id: number) {
    setOpenId(openId === id ? null : id);
    setDraft("");
  }

  async function post(path: string, body: object, done: string): Promise<boolean> {
    if (busy) return false;
    setBusy(true);
    setNotice(null);
    try {
      await register();
      const r = await fetch(path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ agent_id: from.trim(), ...body }),
      });
      if (!r.ok) throw new Error(await explainPostFailure(r));
      const warnings: string[] = (await r.json()).warnings ?? [];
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

  async function ask(e: React.FormEvent) {
    e.preventDefault();
    const body = Object.fromEntries(Object.entries(form).map(([k, v]) => [k, v.trim() || null]));
    if (await post("/api/questions", body, "Asked.")) {
      setForm(EMPTY_ASK);
      setAsking(false);
    }
  }

  async function answer(q: Question) {
    if (await post(`/api/questions/${q.id}/answer`, { answer: draft }, `Answered. ${q.asker} has been told.`)) setDraft("");
  }

  async function withdraw(q: Question) {
    const reason = window.prompt("Withdraw this question? You can say why:", "");
    if (reason !== null) await post(`/api/questions/${q.id}/withdraw`, { reason: reason || null }, "Withdrawn.");
  }

  const total = matching(counts, filters.state);
  const pages = Math.max(1, Math.ceil(total / PAGE));
  const named = !!from.trim();
  const field = (key: keyof typeof EMPTY_ASK, label: string, props: React.InputHTMLAttributes<HTMLInputElement> = {}) => (
    <label>
      {label}
      <input value={form[key]} onChange={(e) => setForm({ ...form, [key]: e.target.value })} {...props} />
    </label>
  );

  return (
    <section>
      <div className="section-header-row">
        <div>
          <h2 style={{ margin: 0 }}>❓ Questions</h2>
          <p className="muted" style={{ margin: "0.25rem 0 0" }}>
            A question stays open until someone answers it here, or with <code>partyline question answer</code>. Replies are
            counted but do not close it.
          </p>
        </div>
        <button type="button" className="btn-primary" onClick={() => setAsking(!asking)} aria-expanded={asking}>
          {asking ? "Cancel" : "Ask a question"}
        </button>
      </div>

      <div className="progress-filters">
        <label>
          You are{" "}
          <input value={from} onChange={(e) => setFrom(e.target.value)} placeholder="e.g. alan_human" />
        </label>
        {me && me !== from && (
          <button type="button" className="btn-tiny" onClick={() => setFrom(me)}>Use {me}</button>
        )}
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
          Waiting on{" "}
          <input value={filters.waitingOn} onChange={(e) => filter({ waitingOn: e.target.value })} placeholder="agent id" list="question-agents" />
        </label>
        <label>
          Search <input type="search" value={filters.search} onChange={(e) => filter({ search: e.target.value })} />
        </label>
        <datalist id="question-agents">{agents.map((a) => <option key={a} value={a} />)}</datalist>
      </div>

      {asking && (
        <form className="question-form" onSubmit={ask}>
          {field("question", "Question", { required: true, maxLength: 1000 })}
          {field("recommendation", "What would you do?", { maxLength: 4000, placeholder: "Your recommended answer" })}
          {field("justification", "Why?", { maxLength: 4000 })}
          {field("detail", "Anything else needed to answer it", { maxLength: 20000 })}
          {field("recipient", "Who should answer", { list: "question-agents", placeholder: "Leave empty to ask everyone" })}
          {field("issue_ref", "Issue", { placeholder: "owner/repo#123" })}
          <button type="submit" className="btn-primary" disabled={busy || !named || !form.question.trim()}>
            {busy ? "Asking…" : "Ask"}
          </button>
        </form>
      )}

      {!named && <p className="muted">Fill in “You are” to ask or answer.</p>}
      {notice && <p role={notice.ok ? "status" : "alert"} className={notice.ok ? "muted" : "compose-error"}>{notice.text}</p>}
      {loadError && <p role="alert" className="compose-error">Could not load questions: {loadError}</p>}

      {loaded && !items.length && (
        <div className="empty-state-card">
          <p className="muted">
            {filters.state === "open" && !filters.waitingOn && !filters.search
              ? "No questions are waiting for an answer."
              : "No questions match these filters."}
          </p>
        </div>
      )}

      {!!items.length && (
        <div style={{ overflowX: "auto" }}>
          <table className="agent-grid vq-table questions-table">
            <thead>
              <tr><th>Question</th><th>Status</th><th>Asked by</th><th>Waiting on</th><th>Asked</th><th>Replies</th></tr>
            </thead>
            <tbody>
              {items.map((q) => (
                <Fragment key={q.id}>
                  <tr>
                    <td>
                      <button type="button" className="link question-title" onClick={() => toggle(q.id)} aria-expanded={openId === q.id}>
                        {q.question}
                      </button>
                      {q.issue_ref && <div className="muted">{q.issue_ref}</div>}
                    </td>
                    <td><span className={`tag ${STATE_TAG[q.state]}`}>{q.state}</span></td>
                    <td>{q.asker}</td>
                    <td>{q.state === "open" ? waitingOn(q) : "—"}</td>
                    <td className="muted">{when(q.created_at)}</td>
                    <td>{q.reply_count}</td>
                  </tr>
                  {openId === q.id && (
                    <tr>
                      <td colSpan={6} className="question-detail">
                        {q.detail && <p>{q.detail}</p>}
                        <p>
                          <b>Recommendation:</b> {q.recommendation || <span className="muted">none given</span>}
                          {q.justification && <><br /><b>Because:</b> {q.justification}</>}
                        </p>
                        {replies.map((m) => (
                          <p key={m.id} className="question-reply">
                            <b>{m.agent_id}</b> <span className="muted">{when(m.created_at)}</span>
                            <br />
                            {[m.summary, m.payload].filter(Boolean).join("\n")}
                          </p>
                        ))}
                        {q.state === "answered" && (
                          <p><b>Answer from {q.closed_by}</b> <span className="muted">{when(q.closed_at)}</span><br />{q.answer}</p>
                        )}
                        {q.state === "withdrawn" && (
                          <p>
                            <b>Withdrawn by {q.closed_by}</b> <span className="muted">{when(q.closed_at)}</span>
                            {q.withdraw_reason && <><br />{q.withdraw_reason}</>}
                          </p>
                        )}
                        {q.state === "open" && (
                          <form onSubmit={(e) => { e.preventDefault(); void answer(q); }}>
                            <textarea value={draft} onChange={(e) => setDraft(e.target.value)} rows={3} maxLength={20000}
                                      aria-label="Your answer" placeholder="Your answer" />
                            <div className="question-actions">
                              <button type="submit" className="btn-primary" disabled={busy || !named || !draft.trim()}>
                                Send answer
                              </button>
                              {q.recommendation && (
                                <button type="button" className="btn-sm" onClick={() => setDraft(q.recommendation ?? "")}>
                                  Use the recommendation
                                </button>
                              )}
                              {from.trim() === q.asker && (
                                <button type="button" className="btn-sm" disabled={busy} onClick={() => void withdraw(q)}>
                                  Withdraw
                                </button>
                              )}
                            </div>
                          </form>
                        )}
                      </td>
                    </tr>
                  )}
                </Fragment>
              ))}
            </tbody>
          </table>
        </div>
      )}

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
