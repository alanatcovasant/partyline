import { useCallback, useEffect, useState } from "react";

/** Turn a rejected post into something the composer can act on.
 *
 *  The server refuses a recipient that has never registered — that is a typo, and a
 *  typo'd handoff is undeliverable forever — and names the ids it probably meant. "HTTP
 *  400" alone would leave the human guessing at exactly the moment we know the answer. */
export async function explainPostFailure(r: Response): Promise<string> {
  try {
    const detail = (await r.json())?.detail;
    if (detail?.error === "unknown_recipient") {
      const near = detail.suggestions?.length
        ? ` Did you mean: ${detail.suggestions.join(", ")}?`
        : "";
      return `No agent has ever registered as "${detail.recipient}", so this could never be delivered.${near}`;
    }
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail) && detail.length)
      return detail.map((e) => String(e?.msg ?? "invalid input").replace(/^Value error, /, "")).join("; ");
  } catch {
    /* fall through to the status code */
  }
  return `HTTP ${r.status}`;
}

/** Who the human at the dashboard is posting as; shared by every form that writes to the line. */
export function useSender() {
  const [from, setFrom] = useState(() => localStorage.getItem("partyline.from") ?? "");
  // The workspace-SSO identity, once resolved. Held in state so a "use my name" button can
  // offer it on demand — the auto-prefill below only fires for an empty box on load.
  const [me, setMe] = useState<string | null>(null);

  // Prefill "from" with the workspace-SSO user (Databricks Apps forwards their identity;
  // see GET /api/whoami). Only fills a still-empty field, so a remembered/typed value and
  // in-flight edits always win. Nulls (local dev, M2M) just leave the placeholder.
  useEffect(() => {
    let cancelled = false;
    fetch("/api/whoami")
      .then((r) => (r.ok ? r.json() : null))
      .then((who) => {
        const name = who?.user_name || who?.email;
        if (cancelled || !name) return;
        setMe(name);
        setFrom((current) => (current ? current : name));
      })
      .catch(() => {}); // best-effort: identity prefill never blocks composing
    return () => {
      cancelled = true;
    };
  }, []);

  /** Remember the name and register it (idempotent upsert), so dashboard posters appear in
   *  Active agents like everyone else on the line. Best-effort: never blocks the post. */
  const register = useCallback(async () => {
    const id = from.trim();
    localStorage.setItem("partyline.from", id);
    await fetch("/api/agents", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        agent_id: id,
        owner: id,
        repo: "dashboard",
        display_name: `${id} (human, via dashboard)`,
      }),
    }).catch(() => {});
  }, [from]);

  return { from, setFrom, me, register };
}
