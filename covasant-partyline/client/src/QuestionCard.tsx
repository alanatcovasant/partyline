import { useEffect, useState } from "react";
import { age, answerBody, cannotAnswer, choices, issueUrl, needsKey, waitingOn, type Question } from "./questionList";

type Reply = { id: number; agent_id: string; summary?: string | null; payload?: string | null; created_at: string };
export type PostQuestion = (path: string, body: object, done: string) => Promise<boolean>;

const when = (iso?: string | null) => (iso ? new Date(iso).toLocaleString() : "");

/** One question. Open: everything needed to answer it, then the options as buttons. Closed: what was decided. */
export function QuestionCard({ q, me, deciders, decisionKey, saveKey, busy, post }: {
  q: Question; me: string; deciders: string[]; decisionKey: string; saveKey: (key: string) => void; busy: boolean; post: PostQuestion;
}) {
  const [chosen, setChosen] = useState<number | null>(null);
  const [note, setNote] = useState("");
  const [showReplies, setShowReplies] = useState(false);
  const [replies, setReplies] = useState<Reply[]>([]);

  useEffect(() => {
    if (!showReplies) return;
    let cancelled = false;
    fetch(`/api/conversations/${q.conversation_id}`)
      .then((r) => (r.ok ? r.json() : []))
      .then((rows: Reply[]) => {
        if (!cancelled) setReplies(rows.filter((m) => m.id > q.id && m.id !== q.answer_message_id));
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [showReplies, q.id, q.conversation_id, q.reply_count, q.answer_message_id]);

  const open = q.state === "open";
  const offered = choices(q);
  const blocked = open ? cannotAnswer(q, me, deciders) : "";
  const keyMissing = open && !blocked && needsKey(me, deciders, decisionKey);
  const issue = issueUrl(q.issue_ref);

  async function send(e: React.FormEvent) {
    e.preventDefault();
    if (await post(`/api/questions/${q.id}/answer`, answerBody(q, chosen, note), `Answered. ${q.asker} has been told.`)) {
      setChosen(null);
      setNote("");
    }
  }

  async function withdraw() {
    const reason = window.prompt("Withdraw this question? You can say why:", "");
    if (reason !== null) await post(`/api/questions/${q.id}/withdraw`, { reason: reason || null }, "Withdrawn.");
  }

  return (
    <article className={`question-card ${open && q.needs_decision ? "needs-decision" : ""}`} aria-label={q.question}>
      <h3>{q.question}</h3>
      <div className="question-meta">
        {q.needs_decision && <span className="tag t-blocked">needs a decision</span>}
        {!open && <span className={`tag ${q.state === "answered" ? "t-done" : ""}`}>{q.state}</span>}
        <span title={when(q.created_at)}>asked by <b>{q.asker}</b>, {age(q.created_at)}{age(q.created_at) === "just now" ? "" : " ago"}</span>
        {open && <span>waiting on {waitingOn(q)}</span>}
        {q.issue_ref && (issue ? <a href={issue} target="_blank" rel="noreferrer">{q.issue_ref}</a> : <span>{q.issue_ref}</span>)}
        <span>#{q.id}</span>
      </div>

      {q.state === "answered" && (
        <p><b>{q.needs_decision ? "Decided" : "Answered"} by {q.closed_by}</b> <span className="muted">{when(q.closed_at)}</span><br />{q.answer}</p>
      )}
      {q.state === "withdrawn" && (
        <p><b>Withdrawn by {q.closed_by}</b> <span className="muted">{when(q.closed_at)}</span>{q.withdraw_reason && <><br />{q.withdraw_reason}</>}</p>
      )}
      {q.detail && <p className="question-context">{q.detail}</p>}

      {open ? (
        <form onSubmit={send}>
          <div className="question-options" role="group" aria-label="Options">
            {offered.map((option, i) => {
              const recommended = option === q.recommendation;
              return (
                <button key={i} type="button" className="question-option" aria-pressed={chosen === i} disabled={!!blocked}
                        onClick={() => setChosen(chosen === i ? null : i)}>
                  {q.options.length > 0 && `${i + 1}. `}{option} {recommended && <span className="tag t-done">recommended</span>}
                  {recommended && q.justification && <small>{q.justification}</small>}
                </button>
              );
            })}
          </div>
          {blocked ? <p className="muted">{blocked}</p> : (
            <>
              <textarea value={note} onChange={(e) => setNote(e.target.value)} rows={2} maxLength={20000}
                        aria-label={chosen === null ? "Your own answer" : "Note"}
                        placeholder={chosen !== null ? "Add a note (optional)" : offered.length ? "Or write your own answer" : "Your answer"} />
              {keyMissing && (
                <label className="question-key">
                  <b>Paste your decision key to send this.</b> This browser remembers it.
                  <input type="password" autoComplete="off" value="" onChange={(e) => saveKey(e.target.value)} />
                </label>
              )}
              <div className="question-actions">
                <button type="submit" className="btn-primary" disabled={busy || keyMissing || (chosen === null && !note.trim())}>
                  {chosen === null ? "Send my own answer" : q.options.length ? `Answer with option ${chosen + 1}` : "Answer as recommended"}
                </button>
              </div>
            </>
          )}
          {me.trim() === q.asker && (
            <div className="question-actions">
              <button type="button" className="btn-sm" disabled={busy} onClick={() => void withdraw()}>Withdraw</button>
            </div>
          )}
        </form>
      ) : (
        q.options.length > 0 && (
          <p className="muted">
            Options: {q.options.join(" · ")}<br />Recommended: {q.recommendation}{q.justification && `, because: ${q.justification}`}
          </p>
        )
      )}

      {q.reply_count > 0 && (
        <button type="button" className="btn-sm" aria-expanded={showReplies} onClick={() => setShowReplies(!showReplies)}>
          {showReplies ? "Hide" : "Show"} {q.reply_count} {q.reply_count === 1 ? "reply" : "replies"}
        </button>
      )}
      {showReplies && replies.map((m) => (
        <p key={m.id} className="question-reply">
          <b>{m.agent_id}</b> <span className="muted">{when(m.created_at)}</span><br />
          {[m.summary, m.payload].filter(Boolean).join("\n")}
        </p>
      ))}
    </article>
  );
}
