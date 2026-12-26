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

export type QuestionCounts = Record<QuestionState, number>;
export const NO_QUESTIONS: QuestionCounts = { open: 0, answered: 0, withdrawn: 0 };

export type QuestionFilters = { state: QuestionState | "all"; waitingOn: string; search: string };

/** Query string for the list (with state and paging) or, without `page`, for the counts. */
export function questionQuery(f: QuestionFilters, page?: { limit: number; offset: number }): string {
  const p = new URLSearchParams();
  if (f.waitingOn.trim()) p.set("waiting_on", f.waitingOn.trim());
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
export function waitingOn(q: Pick<Question, "waiting_on" | "mentions">): string {
  const names = [...new Set([q.waiting_on, ...q.mentions].filter((x): x is string => !!x))];
  if (!names.length) return "anyone";
  return names.length > 3 ? `${names.slice(0, 3).join(", ")} +${names.length - 3}` : names.join(", ");
}
