import { useCallback, useEffect, useRef, useState } from "react";
import { NO_FILTERS, questionQuery, type Question } from "./questionList";

/** A browser notification when a new decision waits on this person (#152), while the dashboard is open in a tab.
 *  On unless switched off, but a browser shows nothing before its user allows it, and it only asks after a click. */

const SWITCH = "partyline.notifyDecisions";
type Decision = Pick<Question, "id" | "question" | "asker">;

/** Decisions that were not there before. `seen` is null until the first look: what was already waiting is not news. */
export function newDecisions<T extends Decision>(seen: Set<number> | null, open: T[]): T[] {
  return seen ? open.filter((q) => !seen.has(q.id)) : [];
}

/** Put to one of these names. Any decision maker may answer any decision, so the server's "waiting on me" also lists the
 *  ones put to somebody else; those are not worth an alert. A decision put to nobody mentions every decision maker. */
export function putTo(q: Pick<Question, "waiting_on" | "mentions">, names: string[]): boolean {
  const mine = names.map((n) => n.toLowerCase());
  return [q.waiting_on, ...q.mentions].some((n) => !!n && mine.includes(n.toLowerCase()));
}

/** One notification however many arrive together. The tag makes several open tabs show it once. */
export function describe(fresh: Decision[]): { title: string; body: string; tag: string } {
  const newest = fresh.reduce((a, b) => (b.id > a.id ? b : a));
  return {
    title: fresh.length === 1 ? "Partyline needs your decision" : `Partyline needs ${fresh.length} decisions from you`,
    body: fresh.length === 1 ? `${newest.question}\nAsked by ${newest.asker}` : fresh.map((q) => `• ${q.question}`).join("\n"),
    tag: `partyline-decision-${newest.id}`,
  };
}

const supported = () => "Notification" in window && "serviceWorker" in navigator;

async function show(title: string, options: NotificationOptions) {
  await navigator.serviceWorker.register("/sw.js");
  await (await navigator.serviceWorker.ready).showNotification(title, { icon: "/favicon.svg", ...options });
}

export type DecisionAlerts = { available: boolean; on: boolean; problem: string; toggle: () => Promise<void> };

export function useDecisionAlerts(person: string | null, names: string[], decides: boolean, newestMessageId: number, openQuestions: () => void): DecisionAlerts {
  const [wanted, setWanted] = useState(() => localStorage.getItem(SWITCH) !== "0");
  const [problem, setProblem] = useState("");
  const [, redraw] = useState(0); // the browser's permission is not React state
  const seen = useRef<Set<number> | null>(null);
  const request = useRef(0);
  const mineToo = useRef(names);
  mineToo.current = names;
  const available = supported() && !!person;
  const on = available && wanted && Notification.permission === "granted";

  // Someone else, or switched on again: whatever is waiting now is the new starting point.
  useEffect(() => {
    seen.current = null;
  }, [person, on]);

  // A new decision is always a new message. Debounced, so a burst of messages costs one request.
  useEffect(() => {
    if (!on || !person) return;
    const t = setTimeout(async () => {
      const mine = ++request.current;
      const query = questionQuery({ ...NO_FILTERS, view: "mine" }, person, { limit: 500, offset: 0 });
      try {
        const r = await fetch(`/api/questions?${query}&needs_decision=true`);
        if (!r.ok || mine !== request.current) return; // the next message tries again
        const open: Question[] = await r.json();
        if (mine !== request.current) return;
        const fresh = newDecisions(seen.current, open).filter((q) => putTo(q, [person, ...mineToo.current]));
        seen.current = new Set(open.map((q) => q.id));
        if (!fresh.length) return;
        const { title, ...options } = describe(fresh);
        await show(title, options);
      } catch (e) {
        console.warn("could not check for new decisions", e);
      }
    }, 250);
    return () => {
      clearTimeout(t);
      request.current++; // an answer still on its way belongs to the previous person or setting
    };
  }, [on, person, newestMessageId]);

  useEffect(() => {
    if (!supported()) return;
    const clicked = (e: MessageEvent) => {
      if (e.data?.type === "open-questions") openQuestions();
    };
    navigator.serviceWorker.addEventListener("message", clicked);
    return () => navigator.serviceWorker.removeEventListener("message", clicked);
  }, [openQuestions]);

  const choose = useCallback((value: boolean) => {
    localStorage.setItem(SWITCH, value ? "1" : "0");
    setWanted(value);
  }, []);

  const turnOn = useCallback(async (clicked: boolean) => {
    try {
      if ((await Notification.requestPermission()) !== "granted") {
        choose(false); // a no is remembered, so the next visit does not ask again
        if (!clicked) return;
        setProblem("This browser blocks notifications for this site. Allow them in its site settings, then try again.");
        return;
      }
      await show("Notifications are on", { body: "You get one when a new decision needs you, while Partyline is open in a tab.", tag: "partyline-on" });
      choose(true);
      redraw((n) => n + 1);
    } catch (e) {
      setProblem(`Notifications could not be turned on: ${e instanceof Error ? e.message : String(e)}`);
    }
  }, [choose]);

  // On by default: whoever decides is asked for permission at their first click. Nobody else is bothered.
  const ask = available && decides && wanted && Notification.permission === "default";
  useEffect(() => {
    if (!ask) return;
    const first = (e: MouseEvent) => {
      if (!(e.target as Element | null)?.closest?.("[data-decision-alerts]")) void turnOn(false); // the switch asks by itself
    };
    document.addEventListener("click", first, { once: true });
    return () => document.removeEventListener("click", first);
  }, [ask, turnOn]);

  const toggle = useCallback(async () => {
    setProblem("");
    if (on) choose(false);
    else await turnOn(true);
  }, [on, choose, turnOn]);

  return { available, on, problem, toggle };
}
