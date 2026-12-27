export type QuestionState = "open" | "answered" | "withdrawn";

export type Question = {
  id: number;
  asker: string;
  waiting_on?: string | null;
  mentions: string[];
  repo?: string | null;
  issue_ref?: string | null;
  question: string;
  detail?: string | null;
  recommendation?: string | null;
  justification?: string | null;
  options: string[];
  needs_decision: boolean;
  addressed_to: "agents" | "decision_makers" | "anyone";
  /** People the issue is assigned to; being one gives no authority to answer. */
  assignees: string[];
  conversation_id: string;
  state: QuestionState;
  answer?: string | null;
  closed_by?: string | null;
  closed_at?: string | null;
  answer_message_id?: number | null;
  withdraw_reason?: string | null;
  created_at: string;
  reply_count: number;
};

/** Per state; `needs_decision` and `oldest_open_at` describe the open ones. */
export type QuestionCounts = Record<QuestionState, number> & { needs_decision: number; oldest_open_at: string | null };
export const NO_QUESTIONS: QuestionCounts = { open: 0, answered: 0, withdrawn: 0, needs_decision: 0, oldest_open_at: null };

export type QuestionView = "mine" | "decisions" | "all";
export type QuestionFilters = { view: QuestionView; state: QuestionState | "all"; askedBy: string; search: string };
export const NO_FILTERS: QuestionFilters = { view: "all", state: "open", askedBy: "", search: "" };

/** Query string for the list (with state and paging) or, without `page`, for the counts. */
export function questionQuery(f: QuestionFilters, me: string, page?: { limit: number; offset: number }): string {
  const p = new URLSearchParams();
  if (f.view === "mine") p.set("waiting_on", me.trim());
  if (f.view === "decisions") p.set("needs_decision", "true");
  if (f.askedBy.trim()) p.set("asked_by", f.askedBy.trim());
  if (f.search.trim()) p.set("q", f.search.trim());
  if (page) {
    if (f.state !== "all") p.set("state", f.state);
    p.set("limit", String(page.limit));
    p.set("offset", String(page.offset));
  }
  return p.toString();
}

/** How many questions the list has in total, so the pager knows where it ends. */
export function matching(counts: QuestionCounts, state: QuestionFilters["state"]): number {
  return state === "all" ? counts.open + counts.answered + counts.withdrawn : counts[state];
}

/** Who an open question is waiting on, in words. */
export function waitingOn(q: Pick<Question, "waiting_on" | "mentions" | "needs_decision">): string {
  if (q.needs_decision) return "a decision maker";
  const names = [...new Set([q.waiting_on, ...q.mentions].filter((x): x is string => !!x))];
  if (!names.length) return "anyone";
  return names.length > 3 ? `${names.slice(0, 3).join(", ")} +${names.length - 3}` : names.join(", ");
}

/** The answers offered as buttons. Plain messages have no options, but may still carry a recommendation. */
export function choices(q: Pick<Question, "options" | "recommendation">): string[] {
  return q.options.length ? q.options : q.recommendation ? [q.recommendation] : [];
}

/** What to send for a chosen button (or none) and the text next to it. */
export function answerBody(q: Pick<Question, "options" | "recommendation">, chosen: number | null, note: string) {
  const text = note.trim();
  if (chosen === null) return { answer: text };
  if (q.options.length) return text ? { choice: chosen + 1, answer: text } : { choice: chosen + 1 };
  return { answer: [choices(q)[chosen], text].filter(Boolean).join("\n\n") };
}

/** Why this person cannot answer this question, or "" when they can. */
export function cannotAnswer(q: Pick<Question, "needs_decision">, me: string, deciders: string[], person: string | null): string {
  if (!me.trim()) return "Fill in “You are” to answer.";
  if (deciders.includes(me.trim()) && me.trim() !== person)
    return person ? `You are signed in as ${person}, so you cannot answer as ${me.trim()}.`
      : "This site cannot verify who is signed in yet, so a decision maker answers with the partyline command.";
  if (q.needs_decision && !deciders.includes(me.trim()))
    return deciders.length ? `Only a decision maker can answer this: ${deciders.join(", ")}.` : "Nobody is a decision maker yet, so this cannot be answered.";
  return "";
}

/** The options typed one per line, without blanks. */
export function parseOptions(text: string): string[] {
  return text.split("\n").map((x) => x.trim()).filter(Boolean);
}

export function issueUrl(ref?: string | null): string | null {
  const m = /^([\w.-]+\/[\w.-]+)#(\d+)$/.exec(ref ?? "");
  return m ? `https://github.com/${m[1]}/issues/${m[2]}` : null;
}

/** How long ago, coarsely: enough to see what has waited too long. */
export function age(iso: string | null | undefined, now = Date.now()): string {
  if (!iso) return "";
  const min = Math.max(0, Math.floor((now - new Date(iso).getTime()) / 60000));
  if (min < 1) return "just now";
  if (min < 60) return `${min}m`;
  return min < 48 * 60 ? `${Math.floor(min / 60)}h` : `${Math.floor(min / 1440)}d`;
}
