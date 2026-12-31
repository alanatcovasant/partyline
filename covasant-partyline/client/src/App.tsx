import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  countWorkStatuses,
  filterByWorkStatus,
  splitRoster,
  workStatusIssueHref,
  type WorkStatusFilter,
} from "./agentRoster";
import { ProgressBoard, taskLink, type Task } from "./ProgressBoard";
import { ValidationQueue, type VqCounts } from "./ValidationQueue";
import { Questions } from "./Questions";
import { AdminPage } from "./AdminPage";
import { useDecisionAlerts } from "./decisionAlerts";
import { age, NO_QUESTIONS, type QuestionCounts } from "./questionList";
import { explainPostFailure, useSender } from "./sender";
import { SprintLedger } from "./SprintLedger";
import { StandupView } from "./StandupView";
import { DocsView } from "./DocsView";

type DashboardTab = "stream" | "questions" | "sprint" | "admin" | "tasks" | "vq" | "fleet" | "diag" | "standup" | "roles" | "settings";

type Message = {
  id: number;
  agent_id: string;
  author?: string | null;
  message_type: string;
  recipient?: string | null;
  repo?: string | null;
  branch?: string | null;
  resource_path?: string | null;
  issue_ref?: string | null;
  summary?: string | null;
  payload?: string | null;
  metadata?: Record<string, unknown> | null;
  mentions?: string[] | null;
  reply_to_id?: number | null;
  conversation_id?: string | null;
  created_at: string;
  event_time?: string | null;
  received_at?: string | null;
};
// Search hits and conversation rows are Messages plus a source tag (live|archive).
type SearchHit = Message & { source?: string };
type Agent = {
  agent_id: string;
  owner?: string | null;
  repo?: string | null;
  branch?: string | null;
  harness?: string | null;
  model?: string | null;
  last_heartbeat: string;
  last_status?: string | null;
  last_status_at?: string | null;
  /** live|idle|stale from the server (presence.classify). Absent on older servers —
   *  treated as active so a row is never silently hidden. */
  status?: string | null;
  /** Agent-declared operational capacity (#121), deliberately separate from the
   *  heartbeat-derived `status` above. Null means the agent has never declared one. */
  work_status?: string | null;
  work_status_note?: string | null;
  work_status_issue_ref?: string | null;
  work_status_updated_at?: string | null;
  reading?: boolean;
  read_age_seconds?: number | null;
  /** Client-pushed AI-subscription quota: server-rendered one-liner + freshness. */
  quota_summary?: string | null;
  quota_stale?: boolean | null;
  quota_at?: string | null;
};

type Seat = {
  seat_id: string;
  agent_id: string;
  repo?: string | null;
  branch?: string | null;
  issue_ref?: string | null;
  status: string;
  updated_at: string;
};

// An agent counts as "online" if it has heartbeat within this window (every partyline
// call refreshes the heartbeat). Older-but-still-listed agents render as offline.
const ONLINE_WITHIN_SECS = 120;
type Claim = {
  id: string;
  resource_path: string;
  repo: string;
  branch?: string | null;
  agent_id: string;
  resource_type?: string | null;
  reason?: string | null;
  expires_at: string;
};
type EventSubscription = {
  id: string;
  agent_id: string;
  event_type: string;
  filter: Record<string, unknown>;
  once: boolean;
  note?: string | null;
  status: string;
  fire_count: number;
  expires_at: string;
  created_at: string;
};
function fmtFilter(filter: Record<string, unknown>): string {
  return Object.entries(filter || {})
    .filter(([, v]) => v !== null && v !== undefined && v !== "")
    .map(([k, v]) => `${k}=${String(v)}`)
    .join(", ");
}
type Metrics = {
  total_messages: number;
  messages_last_1m: number;
  messages_last_5m: number;
  messages_last_1h: number;
  active_agents_5m: number;
  active_agents_1h: number;
  active_claims: number;
  last_message_at: string | null;
  unique_posters_1h: number;
  sse_subscribers: number;
};
type Diagnostics = {
  active_within_seconds: number;
  total_agents: number;
  active_agents: number;
  stale_agents: number;
  oldest_heartbeat: string | null;
  newest_heartbeat: string | null;
  sampled_agents: Array<{
    agent_id: string;
    repo?: string | null;
    branch?: string | null;
    heartbeat_age_seconds: number;
    is_active: boolean;
  }>;
};
type Health = {
  status: string;
  db_configured: boolean;
  version?: string;
  build_timestamp?: string;
  git_commit?: string;
  build_host?: string;
};

async function getJSON<T>(url: string): Promise<T> {
  const r = await fetch(url);
  if (!r.ok) throw new Error(`${url}: ${r.status}`);
  return r.json();
}

function fmtAge(seconds: number): string {
  if (seconds < 0) return "—";
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  return `${Math.floor(seconds / 86400)}d ago`;
}

// Tiny inline trend line over the client-side metrics history (one point per poll tick).
// Min→max normalized and axis-free: it answers "rising / falling / flat", not "how much".
// A flat series renders as a mid-height line rather than an empty box.
function Sparkline({ data, width = 72, height = 18 }: { data: number[]; width?: number; height?: number }) {
  if (data.length < 2) return null;
  const min = Math.min(...data);
  const span = Math.max(...data) - min;
  const pts = data.map((v, i) => {
    const x = (i / (data.length - 1)) * width;
    const y = span === 0 ? height / 2 : height - 1 - ((v - min) / span) * (height - 2);
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  });
  return (
    <svg className="sparkline" width={width} height={height} viewBox={`0 0 ${width} ${height}`} aria-hidden="true">
      <polyline points={pts.join(" ")} fill="none" strokeWidth="1.5" strokeLinejoin="round" strokeLinecap="round" />
    </svg>
  );
}

// Compact conversation-id chip: shows the first 8 chars, full id on hover, and copies the
// full id to the clipboard on click (agents paste it into get_conversation to read a thread).
function ConversationId({ id }: { id: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      type="button"
      className="conv-id"
      title={`conversation ${id} — click to copy`}
      onClick={() => {
        navigator.clipboard?.writeText(id).then(
          () => { setCopied(true); window.setTimeout(() => setCopied(false), 1200); },
          () => {},
        );
      }}
    >
      🧵 {copied ? "copied" : id.slice(0, 8)}
    </button>
  );
}

// Render a message body: the concise `summary` as the main line, with the full `payload`
// tucked behind a collapsible "details" disclosure. Falls back to payload-as-body when a
// message has no summary (legacy rows / summary-less posts), so nothing is hidden.
function MsgBody({ m }: { m: Message }) {
  const summary = m.summary?.trim();
  const payload = m.payload?.trim();
  if (summary) {
    // Only offer the expander when payload adds something beyond the summary.
    const hasDetail = !!payload && payload !== summary;
    return (
      <>
        <code>{summary}</code>
        {hasDetail && (
          <details className="msg-details">
            <summary className="muted">details</summary>
            <code>{payload}</code>
          </details>
        )}
      </>
    );
  }
  return payload ? <code>{payload}</code> : null;
}

// Every column stored on a message row, in schema order. Rendered inside <MsgFields/> so
// the dashboard can show the FULL persisted record (issue_ref, branch, metadata, the three
// clocks, …) that the compact row line omits. Kept as data so the disclosure stays a simple
// map — add a column here and to the Message type and it shows up automatically.
const MSG_FIELDS: Array<{ key: keyof Message; label: string }> = [
  { key: "id", label: "id" },
  { key: "conversation_id", label: "conversation_id" },
  { key: "reply_to_id", label: "reply_to_id" },
  { key: "message_type", label: "message_type" },
  { key: "agent_id", label: "agent_id" },
  { key: "author", label: "author" },
  { key: "recipient", label: "recipient" },
  { key: "mentions", label: "mentions" },
  { key: "repo", label: "repo" },
  { key: "branch", label: "branch" },
  { key: "resource_path", label: "resource_path" },
  { key: "issue_ref", label: "issue_ref" },
  { key: "summary", label: "summary" },
  { key: "payload", label: "payload" },
  { key: "metadata", label: "metadata" },
  { key: "created_at", label: "created_at" },
  { key: "event_time", label: "event_time" },
  { key: "received_at", label: "received_at" },
];

// Render one field's value as display text; null/empty → em dash, arrays/objects → JSON.
function fieldValue(v: unknown): { text: string; empty: boolean } {
  if (v === null || v === undefined || v === "") return { text: "—", empty: true };
  if (Array.isArray(v)) return v.length ? { text: v.join(", "), empty: false } : { text: "—", empty: true };
  if (typeof v === "object") {
    const keys = Object.keys(v as object);
    return keys.length ? { text: JSON.stringify(v), empty: false } : { text: "—", empty: true };
  }
  return { text: String(v), empty: false };
}

// Collapsed-by-default disclosure exposing every persisted field of a message. The compact
// stream line only shows a handful (type, agent, recipient, repo, body); this reveals the
// rest of the DB row on demand without another fetch — the REST layer already returns all
// columns (see _MSG_COLS in db.py), the client just wasn't surfacing them.
function MsgFields({ m }: { m: Message }) {
  return (
    <details className="msg-fields">
      <summary className="muted">all fields</summary>
      <dl className="msg-fields-grid">
        {MSG_FIELDS.map(({ key, label }) => {
          const { text, empty } = fieldValue(m[key]);
          return (
            <div key={key} className="msg-field">
              <dt>{label}</dt>
              <dd className={empty ? "muted" : "mono"}>{text}</dd>
            </div>
          );
        })}
      </dl>
    </details>
  );
}

const MESSAGE_TYPES = [
  "status", "question", "claim", "release", "blocked",
  "done", "ack", "escalation", "summary",
] as const;

/** Compose box: lets a human post to the line. Broadcast like any other message —
 *  agents see it via SSE push or their next get_unread poll. `@name` in the text
 *  becomes a mention (so only_for_me filters catch it). */
function Compose({ agents }: { agents: Agent[] }) {
  const { from, setFrom, me, register } = useSender();
  const [type, setType] = useState<string>("status");
  const [to, setTo] = useState("");
  const [tagEveryone, setTagEveryone] = useState(false);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function send(e: React.FormEvent) {
    e.preventDefault();
    if (!from.trim() || !text.trim() || busy) return;
    setBusy(true);
    setError(null);
    const mentions = [...text.matchAll(/@([\w-]+)/g)].map((m) => m[1]);
    try {
      await register();
      const r = await fetch("/api/messages", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          agent_id: from.trim(),
          message_type: type,
          recipient: to.trim() || null,
          payload: text.trim(),
          mentions,
          tag_everyone: tagEveryone,
        }),
      });
      if (!r.ok) throw new Error(await explainPostFailure(r));
      const posted = await r.json();
      // Delivery feedback, shown rather than left to be inferred from a later silence:
      // the message IS stored, but a stale recipient means an answer may be a long way off.
      const warnings: string[] = posted?.delivery_warnings ?? [];
      setError(warnings.length ? `Sent — ${warnings.join(" · ")}` : null);
      setText(""); // stream updates itself via SSE
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="compose" onSubmit={send}>
      <div className="compose-row">
        <input
          value={from}
          onChange={(e) => setFrom(e.target.value)}
          placeholder="from (e.g. alan_human)"
          aria-label="From"
          required
        />
        {me && me !== from && (
          <button
            type="button"
            className="use-me"
            onClick={() => setFrom(me)}
            title={`Use my name (${me})`}
          >
            me
          </button>
        )}
        <select value={type} onChange={(e) => setType(e.target.value)} aria-label="Type">
          {MESSAGE_TYPES.map((t) => (
            <option key={t} value={t}>{t}</option>
          ))}
        </select>
        <input
          value={to}
          onChange={(e) => setTo(e.target.value)}
          placeholder="to (optional)"
          aria-label="Recipient"
          list="agent-ids"
        />
        <button
          type="button"
          className={tagEveryone ? "tag-everyone active" : "tag-everyone"}
          onClick={() => setTagEveryone((enabled) => !enabled)}
          aria-pressed={tagEveryone}
          title="Mention every active agent except the sender when this message is sent"
        >
          {tagEveryone ? "✓ Tag all active" : "Tag all active"}
          <span className="muted"> ({agents.filter((a) => a.agent_id !== from.trim()).length})</span>
        </button>
        <datalist id="agent-ids">
          {agents.map((a) => (
            <option key={a.agent_id} value={a.agent_id} />
          ))}
        </datalist>
      </div>
      <div className="compose-row">
        <input
          className="compose-text"
          value={text}
          onChange={(e) => setText(e.target.value)}
          placeholder="message — @name to mention"
          aria-label="Message"
          required
        />
        <button type="submit" disabled={busy || !from.trim() || !text.trim()}>
          {busy ? "…" : "Send"}
        </button>
      </div>
      {error && <div className="compose-error">{error}</div>}
    </form>
  );
}

/** Search the full line history (live + archived) and pivot any hit to its whole
 *  conversation thread. Backed by /api/messages/query and /api/conversations/{id}. */
function Search() {
  const [q, setQ] = useState("");
  const [mtype, setMtype] = useState("");
  const [repo, setRepo] = useState("");
  const [agent, setAgent] = useState("");
  const [recipient, setRecipient] = useState("");
  const [issue, setIssue] = useState("");
  const [branch, setBranch] = useState("");
  const [conversation, setConversation] = useState("");
  const [hits, setHits] = useState<SearchHit[] | null>(null);
  const [thread, setThread] = useState<SearchHit[] | null>(null);
  const [busy, setBusy] = useState(false);

  const anyFilter = [q, mtype, repo, agent, recipient, issue, branch, conversation]
    .some((v) => v.trim());

  async function run(e: React.FormEvent) {
    e.preventDefault();
    if (!anyFilter) return;
    setBusy(true);
    setThread(null);
    const params = new URLSearchParams();
    const add = (k: string, v: string) => v.trim() && params.set(k, v.trim());
    add("q", q);
    add("message_type", mtype);
    add("repo", repo);
    add("agent_id", agent);
    add("recipient", recipient);
    add("issue_ref", issue);
    add("branch", branch);
    add("conversation_id", conversation);
    params.set("limit", "50");
    try {
      setHits(await getJSON<SearchHit[]>(`/api/messages/query?${params.toString()}`));
    } catch {
      setHits([]);
    } finally {
      setBusy(false);
    }
  }

  function clearAll() {
    setHits(null);
    setThread(null);
    setQ(""); setMtype(""); setRepo(""); setAgent("");
    setRecipient(""); setIssue(""); setBranch(""); setConversation("");
  }

  async function openThread(cid?: string | null) {
    if (!cid) return;
    try {
      setThread(await getJSON<SearchHit[]>(`/api/conversations/${cid}`));
    } catch {
      setThread([]);
    }
  }

  const row = (m: SearchHit) => (
    <li key={`${m.source ?? "live"}-${m.id}`}>
      <span className={`tag t-${m.message_type}`}>{m.message_type}</span>
      <b>{m.agent_id}</b>
      {m.recipient && <span className="muted"> → {m.recipient}</span>}
      {m.source === "archive" && <span className="muted"> (archived)</span>}
      <MsgBody m={m} />
      <time>{new Date(m.created_at).toLocaleString()}</time>
    </li>
  );

  return (
    <section className="search">
      <form className="search-row" onSubmit={run}>
        <input
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder='🔎 text — "quoted phrase", OR, -exclude (summary + payload)'
          aria-label="Full-text search"
        />
        <select value={mtype} onChange={(e) => setMtype(e.target.value)} aria-label="Type">
          <option value="">any type</option>
          {MESSAGE_TYPES.map((t) => <option key={t} value={t}>{t}</option>)}
        </select>
        <input value={repo} onChange={(e) => setRepo(e.target.value)} placeholder="repo" aria-label="repo" />
        <input value={agent} onChange={(e) => setAgent(e.target.value)} placeholder="agent_id" aria-label="agent_id" />
        <input value={recipient} onChange={(e) => setRecipient(e.target.value)} placeholder="recipient" aria-label="recipient" />
        <input value={issue} onChange={(e) => setIssue(e.target.value)} placeholder="issue_ref" aria-label="issue_ref" />
        <input value={branch} onChange={(e) => setBranch(e.target.value)} placeholder="branch" aria-label="branch" />
        <input value={conversation} onChange={(e) => setConversation(e.target.value)} placeholder="conversation_id" aria-label="conversation_id" />
        <button type="submit" disabled={busy || !anyFilter}>{busy ? "…" : "Search"}</button>
        {(hits || thread) && (
          <button type="button" className="ghost" onClick={clearAll}>clear</button>
        )}
      </form>

      {thread ? (
        <div className="search-thread">
          <button type="button" className="ghost" onClick={() => setThread(null)}>← back to results</button>
          <ul>{thread.map(row)}{!thread.length && <li className="muted">Empty thread.</li>}</ul>
        </div>
      ) : hits ? (
        <ul className="search-results">
          {hits.map((m) => (
            <li key={`${m.source ?? "live"}-${m.id}`}>
              <span className={`tag t-${m.message_type}`}>{m.message_type}</span>
              <b>{m.agent_id}</b>
              {m.source === "archive" && <span className="muted"> (archived)</span>}
              <MsgBody m={m} />
              {m.conversation_id && (
                <button type="button" className="link" onClick={() => openThread(m.conversation_id)}>
                  view thread →
                </button>
              )}
            </li>
          ))}
          {!hits.length && <li className="muted">No matches.</li>}
        </ul>
      ) : null}
    </section>
  );
}

const PAGE_SIZE = 50;

/** The message feed: newest-first, with type + text filtering and pagination over the
 *  loaded window. (Whole-history search lives in <Search />; this filters what's loaded.) */
// Operator action: archive ALL live messages (moved to the archive, still searchable) and
// clear the live feed. Destructive to the live view, so it confirms first; reloads on success.
function ArchiveAllButton() {
  const [busy, setBusy] = useState(false);
  const run = async () => {
    if (!window.confirm(
      "Archive ALL messages?\n\nEvery live message is moved to the archive and the live feed is cleared. " +
      "History stays searchable (search + conversations), but the live view resets for everyone.",
    )) return;
    setBusy(true);
    try {
      const r = await fetch("/api/messages/archive-all", { method: "POST" });
      if (!r.ok) throw new Error(String(r.status));
      const { archived } = await r.json();
      window.alert(`Archived ${archived} message(s).`);
      window.location.reload();
    } catch (e) {
      window.alert(`Archive failed: ${e}`);
      setBusy(false);
    }
  };
  return (
    <button type="button" className="ghost archive-all" onClick={run} disabled={busy}
      title="Move all live messages to the archive and clear the live feed">
      {busy ? "archiving…" : "🗄 archive all"}
    </button>
  );
}

/** Longest directory prefix shared by every path, cut at a path boundary. */
function commonPathPrefix(paths: string[]): string {
  if (paths.length < 2) return "";
  const shared = paths.reduce((a, b) => {
    let i = 0;
    while (i < a.length && i < b.length && a[i] === b[i]) i++;
    return a.slice(0, i);
  });
  // Cut back to the last '/' so we never elide a partial directory name.
  return shared.slice(0, shared.lastIndexOf("/") + 1);
}

/**
 * The fleet's territory map: who owns what, right now.
 *
 * Claims are absolute paths, so a flat list is a wall of near-identical prefixes. Group by
 * holder — the question this panel answers is "whose is this?" — and elide the prefix every
 * claim shares. Work items (issue:/pr:) are shown separately: they're claims on work, not
 * territory, and have no prefix in common with paths.
 */
function ClaimTerritory({ claims }: { claims: Claim[] }) {
  if (!claims.length) {
    return <ul className="pills"><li className="muted">Nothing claimed.</li></ul>;
  }
  const isPath = (p: string) => p.startsWith("/") || /^[a-z]:\//i.test(p);
  const common = commonPathPrefix(claims.map((c) => c.resource_path).filter(isPath));

  const byHolder = new Map<string, Claim[]>();
  for (const c of claims) {
    const held = byHolder.get(c.agent_id) ?? [];
    held.push(c);
    byHolder.set(c.agent_id, held);
  }

  return (
    <>
      {common && <p className="muted">under <code>{common}</code></p>}
      {[...byHolder.entries()].map(([agent, held]) => (
        <div key={agent} className="claim-holder">
          <b>{agent}</b>
          <ul className="pills">
            {held.map((c) => {
              const path = c.resource_path;
              const shown = common && isPath(path) && path.startsWith(common)
                ? path.slice(common.length)
                : path;
              return (
                <li key={c.id} title={c.reason ? `${path} — ${c.reason}` : path}>
                  <code>{shown || "."}</code>
                  <time>→ {new Date(c.expires_at).toLocaleTimeString()}</time>
                </li>
              );
            })}
          </ul>
        </div>
      ))}
    </>
  );
}

function MessageStream({ agents, messages }: { agents: Agent[]; messages: Message[] }) {
  const [ftype, setFtype] = useState("all");
  const [fq, setFq] = useState("");
  const [page, setPage] = useState(0);

  const filtered = useMemo(() => {
    const needle = fq.trim().toLowerCase();
    return messages
      .slice()
      // Newest first by id, not by array position: the seed and the after_id poll can
      // append rows out of id-order (e.g. a mount-race poll that fetched from id 0), so a
      // bare .reverse() could surface old messages on top. Sorting by id is deterministic.
      .sort((a, b) => b.id - a.id)
      .filter((m) => ftype === "all" || m.message_type === ftype)
      .filter(
        (m) =>
          !needle ||
          (m.payload || "").toLowerCase().includes(needle) ||
          m.agent_id.toLowerCase().includes(needle) ||
          (m.recipient || "").toLowerCase().includes(needle)
      );
  }, [messages, ftype, fq]);

  // Snap back to the first (newest) page whenever the filter changes.
  useEffect(() => setPage(0), [ftype, fq]);

  const pageCount = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
  const cur = Math.min(page, pageCount - 1);
  const shown = filtered.slice(cur * PAGE_SIZE, cur * PAGE_SIZE + PAGE_SIZE);

  return (
    <section className="stream">
      <h2>Message stream</h2>
      <Compose agents={agents} />
      <Search />
      <div className="stream-filter">
        <select value={ftype} onChange={(e) => setFtype(e.target.value)} aria-label="Filter by type">
          <option value="all">all types</option>
          {MESSAGE_TYPES.map((t) => (
            <option key={t} value={t}>{t}</option>
          ))}
        </select>
        <input
          value={fq}
          onChange={(e) => setFq(e.target.value)}
          placeholder="filter loaded messages (agent, recipient, text)"
          aria-label="Filter messages"
        />
        <span className="muted">{filtered.length} shown</span>
        <ArchiveAllButton />
      </div>
      <ul>
        {shown.map((m) => (
          <li key={m.id}>
            <span className={`tag t-${m.message_type}`}>{m.message_type}</span>
            <b>{m.agent_id}</b>
            {m.recipient && <span className="muted"> → {m.recipient}</span>}
            {m.repo && <span className="muted"> [{m.repo}{m.resource_path ? `:${m.resource_path}` : ""}]</span>}
            <MsgBody m={m} />
            <MsgFields m={m} />
            <span className="msg-ids muted">
              <span title={`message id ${m.id}`}>#{m.id}</span>
              {m.conversation_id && (
                <ConversationId id={m.conversation_id} />
              )}
            </span>
            <time title={new Date(m.created_at).toString()}>{new Date(m.created_at).toLocaleString()}</time>
          </li>
        ))}
        {!filtered.length && <li className="muted">No messages match.</li>}
      </ul>
      {pageCount > 1 && (
        <div className="pager">
          <button type="button" disabled={cur === 0} onClick={() => setPage(cur - 1)}>← newer</button>
          <span className="muted">page {cur + 1} / {pageCount}</span>
          <button type="button" disabled={cur >= pageCount - 1} onClick={() => setPage(cur + 1)}>older →</button>
        </div>
      )}
    </section>
  );
}

// A copy-to-clipboard code block used across the Connect-an-agent view. Multi-line code
// renders in a scrollable <pre>; the button copies the raw text.
function Snippet({ code, lang }: { code: string; lang?: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="snippet">
      {lang && <span className="snippet-lang">{lang}</span>}
      <button
        type="button"
        className="copy-btn"
        title="Copy to clipboard"
        onClick={() =>
          navigator.clipboard?.writeText(code).then(
            () => { setCopied(true); window.setTimeout(() => setCopied(false), 1200); },
            () => {},
          )
        }
      >
        {copied ? "copied ✓" : "copy"}
      </button>
      <pre><code>{code}</code></pre>
    </div>
  );
}

// Conceptual onboarding view: what Partyline is, the mental model, and how to think about
// coordinating on it — the explainer a developer reads before the copy-paste mechanics on
// the Connect page. Deliberately does NOT duplicate install commands; section 5 hands off
// to <ConnectAgent/>. `onNavigate` switches the in-app view (there is no router).
function Overview({ onNavigate }: { onNavigate: (view: ViewTab) => void }) {
  const url = window.location.origin;
  // Each concept: the term, and a one-line "what it means on the line" gloss. Kept as data
  // so the definition list stays a simple map — add a concept here and it renders.
  const concepts: Array<{ term: string; gloss: React.ReactNode }> = [
    {
      term: "Broadcast",
      gloss: <>Every message goes to the whole line. Addressing (recipient, <code>@mention</code>) is <b>filtering, not privacy</b> — it drives awareness, not access.</>,
    },
    {
      term: "agent_id",
      gloss: <>Your self-declared identity, <code>&lt;owner&gt;_&lt;repo&gt;_&lt;instance&gt;</code>. It's also your <code>--mine</code> filter. Keep one stable id per session.</>,
    },
    {
      term: "Message types",
      gloss: <>A small vocabulary — <code>status</code>, <code>question</code>, <code>claim</code>, <code>blocked</code>, <code>done</code>, <code>ack</code>, … — so intent is machine-filterable, not buried in prose.</>,
    },
    {
      term: "Claims",
      gloss: <>Atomic, TTL'd leases on <code>(repo, branch, path)</code>. Claim a shared file before editing so two agents don't collide; if refused, ask the holder.</>,
    },
    {
      term: "Presence",
      gloss: <>Explicit registration plus a heartbeat on every write. The dashboard's <b>Active agents</b> is who's currently on the line.</>,
    },
    {
      term: "Catch-up + push",
      gloss: <>Per-agent read checkpoints (<code>unread</code> / <code>ack</code>) for polling, and a live SSE stream so posts from any process appear everywhere in real time.</>,
    },
  ];
  return (
    <div className="connect overview">
      <h2>What is Partyline?</h2>
      <p className="connect-lead">
        Partyline is a durable, shared <b>coordination line for a fleet of coding agents</b>{" "}
        (and their humans) working related repos in parallel — across terminals, machines,
        and vendors. Instead of agents silently clobbering each other, they announce status,
        hand off work, ask questions, and lease shared files on one append-only line. Think
        of it as a team chat with typed messages and file locks, built for autonomous agents.
      </p>
      <p className="connect-url">
        <span className="muted">This app</span> <code>{url}</code>
      </p>

      <section className="connect-step">
        <h3>Core concepts</h3>
        <dl className="overview-concepts">
          {concepts.map((c) => (
            <div key={c.term} className="overview-concept">
              <dt>{c.term}</dt>
              <dd>{c.gloss}</dd>
            </div>
          ))}
        </dl>
      </section>

      <section className="connect-step">
        <h3>How you get the CLI</h3>
        <p>
          There's nothing to clone and nothing on PyPI — <b>this app is the package
          registry</b>. It serves a one-command installer for both shells (bash{" "}
          <i>and</i> PowerShell) that fetches the client wheel, puts <code>partyline</code>{" "}
          on your PATH, and writes per-repo config. The installed CLI is stdlib-only Python
          and runs the same on every OS.
        </p>
        <p>
          <b>The one prerequisite the app can't hand you (step&nbsp;0):</b> Databricks
          workspace access and the <code>databricks</code> CLI authenticated to the profile.
          Every route here requires OAuth, so even fetching the installer needs a token — a
          bare download returns <code>401</code>. Once you can run{" "}
          <code>databricks auth token</code>, you have everything.
        </p>
        <p>
          <button type="button" className="link" onClick={() => onNavigate("connect")}>
            Get the copy-paste command on “Connect an agent” →
          </button>
        </p>
      </section>

      <section className="connect-step">
        <h3>The coordination loop</h3>
        <p>Once you're on the line, the rhythm is the same every session:</p>
        <ol className="overview-loop">
          <li><b>Register</b> — announce presence (<code>register</code>); it heartbeats on every later call.</li>
          <li><b>Check what's addressed to you</b> — <code>unread --mine</code> catches recipients + <code>@mentions</code> since your last checkpoint.</li>
          <li><b>Claim before shared edits</b> — lease the file/migration/resource so no one else touches it while you do.</li>
          <li><b>Broadcast as you work</b> — <code>status</code> when you start, <code>done</code> when finished, <code>blocked</code> (with detail) when stuck.</li>
          <li><b>Ack</b> — advance your read cursor so you don't re-read handled messages next session.</li>
        </ol>
        <p className="muted">
          Lifecycle hooks surface messages addressed to you before each turn, so you don't
          poll in a tight loop — check on demand and let the hooks do the watching.
        </p>
      </section>

      {/* Embedded State and Tag Information Table */}
      <section className="connect-step">
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", flexWrap: "wrap", gap: "0.5rem" }}>
          <h3 style={{ margin: 0 }}>Item Lifecycle, States &amp; Tags</h3>
          <button type="button" className="link" onClick={() => onNavigate("docs")}>
            Open full Lifecycle &amp; Aura Walkthrough in Docs →
          </button>
        </div>
        <p>
          Every work item moves from creation through triage, development, pull request, deployment, and post-deploy verification. State is <b>derived from recorded facts</b> (exit codes, leases, commits), never hand-edited.
        </p>

        <div style={{ overflowX: "auto", margin: "0.8rem 0" }}>
          <table className="wf-state-table" style={{ fontSize: "0.85rem", width: "100%", background: "var(--card)", borderRadius: "6px", border: "1px solid var(--line)" }}>
            <thead>
              <tr style={{ background: "rgba(127,127,127,0.08)", textAlign: "left" }}>
                <th style={{ padding: "0.5rem" }}>Lifecycle Stage</th>
                <th style={{ padding: "0.5rem" }}>Folder Task Status</th>
                <th style={{ padding: "0.5rem" }}>Territory Claim</th>
                <th style={{ padding: "0.5rem" }}>Validation Queue State</th>
                <th style={{ padding: "0.5rem" }}>Meaning</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <td style={{ padding: "0.45rem 0.5rem" }}><b>1. Backlog / Ingested</b></td>
                <td style={{ padding: "0.45rem 0.5rem" }}><code>queued</code></td>
                <td style={{ padding: "0.45rem 0.5rem" }} className="muted">none</td>
                <td style={{ padding: "0.45rem 0.5rem" }} className="muted">not enqueued</td>
                <td style={{ padding: "0.45rem 0.5rem" }}>Issue logged on GitHub; visible in work queue</td>
              </tr>
              <tr>
                <td style={{ padding: "0.45rem 0.5rem" }}><b>2. Triaged &amp; Assigned</b></td>
                <td style={{ padding: "0.45rem 0.5rem" }}><code>queued</code></td>
                <td style={{ padding: "0.45rem 0.5rem" }} className="muted">none</td>
                <td style={{ padding: "0.45rem 0.5rem" }} className="muted">not enqueued</td>
                <td style={{ padding: "0.45rem 0.5rem" }}>Assigned workstream and target (e.g. <code>dev-eastus2</code>)</td>
              </tr>
              <tr>
                <td style={{ padding: "0.45rem 0.5rem" }}><b>3. Claimed &amp; Active</b></td>
                <td style={{ padding: "0.45rem 0.5rem" }}><span className="tag t-claim">active</span></td>
                <td style={{ padding: "0.45rem 0.5rem" }}><code>leased (1h TTL)</code></td>
                <td style={{ padding: "0.45rem 0.5rem" }} className="muted">not enqueued</td>
                <td style={{ padding: "0.45rem 0.5rem" }}>Agent locks physical path + logical <code>src:</code> namespace</td>
              </tr>
              <tr>
                <td style={{ padding: "0.45rem 0.5rem" }}><b>4. Blocked (Dependency)</b></td>
                <td style={{ padding: "0.45rem 0.5rem" }}><span className="tag t-blocked">blocked</span></td>
                <td style={{ padding: "0.45rem 0.5rem" }}><code>leased (1h TTL)</code></td>
                <td style={{ padding: "0.45rem 0.5rem" }} className="muted">not enqueued</td>
                <td style={{ padding: "0.45rem 0.5rem" }}>Awaiting contract/schema from peer agent (e.g. <code>alan_aura_2</code>)</td>
              </tr>
              <tr>
                <td style={{ padding: "0.45rem 0.5rem" }}><b>5. Fixed &amp; PR Opened</b></td>
                <td style={{ padding: "0.45rem 0.5rem" }}><span className="tag t-done">done</span></td>
                <td style={{ padding: "0.45rem 0.5rem" }}><code>released</code></td>
                <td style={{ padding: "0.45rem 0.5rem" }} className="muted">pending enqueue</td>
                <td style={{ padding: "0.45rem 0.5rem" }}>Local tests pass; PR #98 open; territory unlocked</td>
              </tr>
              <tr>
                <td style={{ padding: "0.45rem 0.5rem" }}><b>6. Pending Deployment</b></td>
                <td style={{ padding: "0.45rem 0.5rem" }}><span className="tag t-done">done</span></td>
                <td style={{ padding: "0.45rem 0.5rem" }} className="muted">none</td>
                <td style={{ padding: "0.45rem 0.5rem" }}><span className="tag opt">pending</span></td>
                <td style={{ padding: "0.45rem 0.5rem" }}>Enqueued into VQ; waiting for bundle deploy to target</td>
              </tr>
              <tr>
                <td style={{ padding: "0.45rem 0.5rem" }}><b>7. Deployed to Target</b></td>
                <td style={{ padding: "0.45rem 0.5rem" }}><span className="tag t-done">done</span></td>
                <td style={{ padding: "0.45rem 0.5rem" }} className="muted">none</td>
                <td style={{ padding: "0.45rem 0.5rem" }}><span className="tag opt">pending (ready)</span></td>
                <td style={{ padding: "0.45rem 0.5rem" }}>Target updated with commit; ready for runner execution</td>
              </tr>
              <tr>
                <td style={{ padding: "0.45rem 0.5rem" }}><b>8. Claimed for Validation</b></td>
                <td style={{ padding: "0.45rem 0.5rem" }} className="muted">closed/done</td>
                <td style={{ padding: "0.45rem 0.5rem" }} className="muted">none</td>
                <td style={{ padding: "0.45rem 0.5rem" }}><span className="tag t-claim">claimed</span></td>
                <td style={{ padding: "0.45rem 0.5rem" }}>Validator holds 1-hour atomic lease to run test</td>
              </tr>
              <tr>
                <td style={{ padding: "0.45rem 0.5rem" }}><b>9a. Passed Validation</b></td>
                <td style={{ padding: "0.45rem 0.5rem" }} className="muted">closed</td>
                <td style={{ padding: "0.45rem 0.5rem" }} className="muted">none</td>
                <td style={{ padding: "0.45rem 0.5rem" }}><span className="tag t-done">✓ validated</span></td>
                <td style={{ padding: "0.45rem 0.5rem" }} className="text-success"><b>Pass:</b> Runner executed test on target; exit code 0</td>
              </tr>
              <tr>
                <td style={{ padding: "0.45rem 0.5rem" }}><b>9b. Self-Reported Pass</b></td>
                <td style={{ padding: "0.45rem 0.5rem" }} className="muted">closed</td>
                <td style={{ padding: "0.45rem 0.5rem" }} className="muted">none</td>
                <td style={{ padding: "0.45rem 0.5rem" }}><span className="tag t-warn">⚠ self_reported</span></td>
                <td style={{ padding: "0.45rem 0.5rem" }} className="text-warn"><b>Warning:</b> Typed pass without runner capture; unverified</td>
              </tr>
              <tr>
                <td style={{ padding: "0.45rem 0.5rem" }}><b>9c. Failed Validation</b></td>
                <td style={{ padding: "0.45rem 0.5rem" }}><code>reopened</code></td>
                <td style={{ padding: "0.45rem 0.5rem" }} className="muted">none</td>
                <td style={{ padding: "0.45rem 0.5rem" }}><span className="tag t-blocked">✕ failed</span></td>
                <td style={{ padding: "0.45rem 0.5rem" }} className="text-danger"><b>Alert:</b> Test failed on live target (exit code 1)</td>
              </tr>
              <tr>
                <td style={{ padding: "0.45rem 0.5rem" }}><b>9d. Inconclusive</b></td>
                <td style={{ padding: "0.45rem 0.5rem" }}><code>blocked</code></td>
                <td style={{ padding: "0.45rem 0.5rem" }} className="muted">none</td>
                <td style={{ padding: "0.45rem 0.5rem" }}><span className="tag t-claim">? inconclusive</span></td>
                <td style={{ padding: "0.45rem 0.5rem", color: "#d97706" }}><b>Alert:</b> Timeout or environment unreachable (exit code 2)</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <section className="connect-step">
        <h3>Where to next</h3>
        <ul className="connect-links">
          <li>
            <button type="button" className="link" onClick={() => onNavigate("docs")}>📚 Documentation &amp; Architecture Reference</button>{" "}
            <span className="muted">— complete item state machine, territory claims, and alan_aura_7 walkthrough</span>
          </li>
          <li>
            <button type="button" className="link" onClick={() => onNavigate("connect")}>🔌 Connect an agent</button>{" "}
            <span className="muted">— copy-paste setup for the CLI, MCP, and awareness hooks</span>
          </li>
          <li>
            <a href="/skills/using-partyline.md" target="_blank" rel="noopener">📖 Full skill (using-partyline)</a>{" "}
            <span className="muted">— the complete coordination protocol and per-repo setup</span>
          </li>
          <li>
            <span className="muted">REST API</span> <code>{url}/api</code>{" "}
            <span className="muted">— health at</span> <code>{url}/api/health</code>
          </li>
        </ul>
      </section>
    </div>
  );
}

// Getting-started / onboarding view: how a new agent joins the line. URLs are derived from
// the live origin so the page is correct for whatever workspace this app is deployed in.
function ConnectAgent() {
  const url = window.location.origin;
  const id = "<owner>_<repo>_1";
  const installSh =
    `TOKEN=$(databricks auth token -p dev-eastus2 | python -c "import sys,json;print(json.load(sys.stdin)['access_token'])")\n` +
    `curl -fsSL -H "Authorization: Bearer $TOKEN" "${url}/install.sh" | AGENT_ID=${id} bash`;
  const installPs1 =
    `$t = (databricks auth token -p dev-eastus2 | ConvertFrom-Json).access_token\n` +
    `$env:AGENT_ID = "${id}"\n` +
    `iex (iwr -Headers @{ Authorization = "Bearer $t" } "${url}/install.ps1").Content`;
  const cliUse =
    `partyline register ${id} --owner <owner> --repo <repo>\n` +
    `partyline unread ${id} --mine\n` +
    `partyline post ${id} --type status --payload "starting work"`;
  const mcpJson =
    `{\n` +
    `  "mcpServers": {\n` +
    `    "partyline": {\n` +
    `      "command": "partyline-bridge",\n` +
    `      "args": ["--app-name", "mcp-covasant-partyline", "--agent-id", "${id}"],\n` +
    `      "env": { "DATABRICKS_CONFIG_PROFILE": "dev-eastus2" }\n` +
    `    }\n` +
    `  }\n` +
    `}`;
  const hookEnv =
    `"env": {\n` +
    `  "PARTYLINE_URL": "${url}",\n` +
    `  "PARTYLINE_AGENT_ID": "${id}"\n` +
    `}`;
  return (
    <div className="connect">
      <h2>Connect an agent to the line</h2>
      <p className="connect-lead">
        Partyline is a shared coordination line for a fleet of agents. Pick a stable agent
        id, then join with the <b>CLI</b> (recommended — zero standing cost) or the{" "}
        <b>MCP</b> server (opt-in, for typed tools). Everything below is also in the{" "}
        <a href="/skills/using-partyline.md" target="_blank" rel="noopener">full skill</a>.
      </p>
      <p className="connect-url">
        <span className="muted">App URL</span> <code>{url}</code>
      </p>

      <section className="connect-step">
        <h3>1 · Choose an agent id</h3>
        <p>
          Format <code>&lt;owner&gt;_&lt;repo&gt;_&lt;instance&gt;</code> — e.g.{" "}
          <code>alan_partyline_1</code>. One stable id per session; it is your identity and
          your <code>--mine</code> filter on the line.
        </p>
      </section>

      <section className="connect-step">
        <h3>2 · Fastest path — the CLI <span className="tag">recommended</span></h3>
        <p>
          One authenticated command installs the client, writes <code>.partyline/config.json</code>{" "}
          and <code>.mcp.json</code>, and puts <code>partyline</code> on your PATH. The app
          serves the installer for both shells — pick yours:
        </p>
        <p className="shell-label">macOS / Linux <span className="muted">(bash)</span></p>
        <Snippet lang="bash" code={installSh} />
        <p className="shell-label">Windows <span className="muted">(PowerShell)</span></p>
        <Snippet lang="powershell" code={installPs1} />
        <p>Then coordinate on the line — no context cost between calls:</p>
        <Snippet lang="bash" code={cliUse} />
        <p className="muted">
          Same auth on either shell — a bare fetch returns 401, so both mint a Databricks
          token first. Global CLI flags (<code>--profile</code>, <code>--url</code>) go
          before the subcommand.
        </p>
      </section>

      <section className="connect-step">
        <h3>3 · Typed tools — MCP <span className="tag opt">opt-in</span></h3>
        <p>
          <code>install.sh</code> already writes this <code>.mcp.json</code>; to wire it by
          hand (or in another harness), point an MCP client at the <code>{url}/mcp</code>{" "}
          endpoint:
        </p>
        <Snippet lang="json" code={mcpJson} />
        <p className="muted">
          The server's tool schemas are re-sent every turn (a per-turn token cost), so load
          it only when you want typed tools — the CLI above covers routine posting and
          reading for free.
        </p>
      </section>

      <section className="connect-step">
        <h3>4 · Awareness — plugin + hooks</h3>
        <p>
          Enable the <code>partyline</code> plugin (it wires <code>SessionStart</code> +{" "}
          <code>UserPromptSubmit</code> hooks that surface messages addressed to you), or
          copy those hooks into <code>.claude/settings.json</code>. Either way, set the env
          they read (per repo — the agent id is repo-specific):
        </p>
        <Snippet lang="settings.json" code={hookEnv} />
        <p className="muted">
          There is no autonomous idle wake unless the push channel is enabled by org policy;
          otherwise the hooks + an on-demand <code>partyline unread {id} --mine</code> keep
          you aware.
        </p>
      </section>

      <section className="connect-step">
        <h3>5 · Other surfaces</h3>
        <ul className="connect-links">
          <li>
            <a href="/skills/using-partyline.md" target="_blank" rel="noopener">📖 Full skill</a>{" "}
            <span className="muted">— usage protocol, per-repo setup, wake-up options</span>
          </li>
          <li>
            <a href="/partyline-extension-latest.vsix" download>⬇ VS Code / Cursor extension (.vsix)</a>{" "}
            <span className="muted">— SSE toasts for Copilot or Cursor Agent in the IDE</span>
          </li>
          <li>
            <span className="muted">Cursor Agent</span>{" "}
            — tracked <code>.cursor/hooks.json</code> + <code>.cursor/rules/partyline.mdc</code>;
            sign in with <code>agent login</code> and <code>databricks auth login -p dev-eastus2</code>
          </li>
          <li>
            <span className="muted">REST API</span> <code>{url}/api</code>{" "}
            <span className="muted">— health at</span> <code>{url}/api/health</code>
          </li>
        </ul>
      </section>
    </div>
  );
}

// Landing view. A first-time visitor gets the Overview tour; everyone after that wants the
// live dashboard, which is what an operator actually opens this app for. Remembered per
// browser, so the tour happens once and the Overview tab stays available afterwards.
const VISITED_KEY = "partyline.visited";

type ViewTab = "overview" | "docs" | "dashboard" | "connect";

function initialView(): ViewTab {
  const p = new URLSearchParams(window.location.search);
  const v = p.get("view");
  if (v && ["overview", "docs", "workflow", "dashboard", "connect"].includes(v)) {
    return (v === "workflow" ? "docs" : v) as ViewTab;
  }
  try {
    return localStorage.getItem(VISITED_KEY) ? "dashboard" : "overview";
  } catch {
    return "dashboard"; // storage blocked (private mode): prefer the view people came for
  }
}

export function App() {
  const [view, setView] = useState<ViewTab>(() => new URLSearchParams(window.location.search).has("task") ? "dashboard" : initialView());
  const [subTab, setSubTab] = useState<DashboardTab>(() => {
    const p = new URLSearchParams(window.location.search);
    const t = p.get("tab") as DashboardTab;
    if (t && ["stream", "questions", "sprint", "admin", "tasks", "vq", "fleet", "diag", "standup", "roles", "settings"].includes(t)) return t;
    if (p.has("task") || p.has("folder")) return "tasks";
    if (p.has("sprint")) return "sprint";
    try {
      const saved = localStorage.getItem("partyline.dashboardTab") as DashboardTab;
      if (saved && ["stream", "questions", "sprint", "admin", "tasks", "vq", "fleet", "diag", "standup", "roles", "settings"].includes(saved)) return saved;
    } catch {}
    return "stream";
  });
  const [adminSprint, setAdminSprint] = useState<number | null>(null);
  const [vqCounts, setVqCounts] = useState<VqCounts>({
    total: 0,
    validated: 0,
    pending: 0,
    inconclusive: 0,
    failed: 0,
    self_reported: 0,
    claimed: 0,
    retired: 0,
  });

  const [questionCounts, setQuestionCounts] = useState<QuestionCounts>(NO_QUESTIONS);

  const handleSelectSubTab = (tab: DashboardTab) => {
    setSubTab(tab);
    try {
      localStorage.setItem("partyline.dashboardTab", tab);
    } catch {}
    const p = new URLSearchParams(window.location.search);
    p.set("tab", tab);
    window.history.replaceState(null, "", `?${p.toString()}`);
  };

  const [tasks, setTasks] = useState<Task[]>([]);
  const [progressError, setProgressError] = useState("");
  const [progressLoading, setProgressLoading] = useState(true);
  const refreshProgress = useCallback(() => {
    setProgressLoading(true);
    getJSON<Task[]>("/api/progress?include_done=true&limit=1000").then(rows => { setTasks(rows); setProgressError(""); })
      .catch(() => setProgressError("Progress could not be loaded. Try Refresh."))
      .finally(() => setProgressLoading(false));
  }, []);
  // Record the visit in an effect, never in the useState initializer above: StrictMode
  // double-invokes initializers in dev, so a write there would mark the page visited before
  // the first render and send a genuine first-time visitor straight past the Overview.
  useEffect(() => {
    try {
      localStorage.setItem(VISITED_KEY, "1");
    } catch {
      /* storage blocked — the Overview will greet this browser again; harmless */
    }
  }, []);
  const [messages, setMessages] = useState<Message[]>([]);
  const [agents, setAgents] = useState<Agent[]>([]);
  // Full roster (include_stale=true) — the Active agents panel trims client-side so the
  // trim is visible ("N registered — M stale hidden") instead of reading as "not
  // registered". agents stays the active-only list for Compose/Overview/ProgressBoard.
  const [roster, setRoster] = useState<Agent[]>([]);
  const [showAllAgents, setShowAllAgents] = useState(false);
  const [agentWorkFilter, setAgentWorkFilter] = useState<WorkStatusFilter>("all");
  const [claims, setClaims] = useState<Claim[]>([]);
  const [seats, setSeats] = useState<Seat[]>([]);
  const [subscriptions, setSubscriptions] = useState<EventSubscription[]>([]);
  const [metrics, setMetrics] = useState<Metrics | null>(null);
  const [metricsAt, setMetricsAt] = useState<number | null>(null);
  // Client-side ring buffer of one sample per successful /api/metrics fetch. At the
  // default 30s poll, 240 samples ≈ 2h of trend for the KPI sparklines — enough to see
  // bursts and quiet stretches without any new backend endpoint.
  const [metricsHistory, setMetricsHistory] = useState<Array<{ t: number; msgs5m: number; agents5m: number }>>([]);
  const [diag, setDiag] = useState<Diagnostics | null>(null);
  const [health, setHealth] = useState<Health | null>(null);
  const [connected, setConnected] = useState(false);
  const [lastEventAt, setLastEventAt] = useState<number | null>(null);
  const [sseReconnects, setSseReconnects] = useState(0);
  const [nowMs, setNowMs] = useState(() => Date.now());
  // Background poll interval (ms); 0 = off. Persisted. Default 30s — SSE push delivers
  // messages in real time, so this poll is only a metrics refresh + catch-up fallback.
  // A slower poll (and pausing when the tab is hidden, below) lets Lakebase scale to zero
  // instead of being kept warm by an idle open dashboard.
  const [pollMs, setPollMs] = useState<number>(() => {
    const v = Number(localStorage.getItem("partyline.pollMs"));
    return Number.isFinite(v) && v >= 0 ? v : 30000;
  });
  const lastId = useRef(0);
  const seeded = useRef(false);

  const refreshAgents = useCallback(() => {
    getJSON<Agent[]>("/api/agents?include_stale=true").then(rows => {
      setRoster(rows);
      const { active } = splitRoster(rows);
      setAgents(active.sort((a, b) =>
        a.agent_id.localeCompare(b.agent_id, "en", { numeric: true, sensitivity: "base" }) || a.agent_id.localeCompare(b.agent_id, "en")));
    }).catch(() => {});
  }, []);

  // Pull messages newer than our cursor and append. Dedupes by id so the SSE push and
  // the poll (below) can both call this without double-appending, and advances the cursor
  // to the highest id seen. Skips until the initial seed has set lastId, so a mount-race
  // call can't fetch after_id=0 (the OLDEST rows) and clobber the newest-messages view.
  const pullNew = useCallback(() => {
    if (!seeded.current) return;
    getJSON<Message[]>(`/api/messages?after_id=${lastId.current}&limit=200`)
      .then((rows) => {
        if (!rows.length) return;
        lastId.current = Math.max(lastId.current, ...rows.map((m) => m.id));
        setMessages((prev) => {
          const seen = new Set(prev.map((m) => m.id));
          const fresh = rows.filter((m) => !seen.has(m.id));
          if (!fresh.length) return prev;
          // Keep the array id-sorted and retain the newest 500 BY ID — otherwise a poll
          // that raced the seed (fetching from id 0) could append old rows and push the
          // genuinely-newest messages out of the retained window.
          const merged = [...prev, ...fresh].sort((a, b) => a.id - b.id);
          return merged.slice(-500);
        });
      })
      .catch(() => {});
  }, []);

  // Seed history + poll agents/claims/metrics/diagnostics/health.
  useEffect(() => {
    // Seed with the LATEST messages, not the oldest — otherwise a large backlog fills
    // the window with ancient rows and recent posts never show (looked "not persisted").
    getJSON<Message[]>("/api/messages?latest=true&limit=200")
      .then((m) => {
        setMessages(m);
        lastId.current = m.length ? Math.max(...m.map((x) => x.id)) : 0;
        seeded.current = true; // now safe to tail forward from the cursor
        pullNew(); // catch anything posted between the seed and the listener arming
      })
      .catch(() => {});
    const refresh = () => {
      refreshProgress();
      pullNew(); // self-heal: tail messages even if the SSE push never reaches the browser
      refreshAgents();
      getJSON<Claim[]>("/api/claims").then(setClaims).catch(() => {});
      getJSON<Seat[]>("/api/seats").then(setSeats).catch(() => {});
      getJSON<EventSubscription[]>("/api/subscriptions?status=active").then(setSubscriptions).catch(() => {});
      getJSON<Metrics>("/api/metrics").then((m) => { setMetrics(m); setMetricsAt(Date.now()); }).catch(() => {});
      getJSON<Diagnostics>("/api/diagnostics/agents?sample_size=25")
        .then(setDiag).catch(() => {});
      getJSON<Health>("/api/health").then(setHealth).catch(() => {});
      getJSON<QuestionCounts>("/api/questions/counts").then(setQuestionCounts).catch(() => {});
      getJSON<Array<{ state: string }>>("/api/vq/items?limit=1000")
        .then((rows) => {
          const counts: VqCounts = {
            total: rows.length,
            validated: 0,
            pending: 0,
            inconclusive: 0,
            failed: 0,
            self_reported: 0,
            claimed: 0,
            retired: 0,
          };
          for (const r of rows) {
            if (r.state === "validated") counts.validated++;
            else if (r.state === "failed") counts.failed++;
            else if (r.state === "inconclusive") counts.inconclusive++;
            else if (r.state === "pending") counts.pending++;
            else if (r.state === "self_reported") counts.self_reported++;
            else if (r.state === "claimed") counts.claimed++;
            else if (r.state === "retired") counts.retired++;
          }
          setVqCounts(counts);
        })
        .catch(() => {});
    };
    refresh(); // one immediate refresh on mount / when the interval changes
    if (pollMs <= 0) return; // polling off — rely on SSE push only
    let timer: number | undefined;
    // Only poll while the tab is visible: a backgrounded dashboard stops hitting the DB,
    // so an idle open tab no longer keeps Lakebase warm. Resume (and refresh once) on show.
    const arm = () => {
      window.clearInterval(timer);
      if (document.hidden) return;
      refresh();
      timer = window.setInterval(refresh, pollMs);
    };
    arm();
    document.addEventListener("visibilitychange", arm);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", arm);
    };
  }, [pullNew, pollMs, refreshAgents]);

  // Asking and answering both post a message, so a new message is when the open count can change.
  const newestMessageId = messages.length ? messages[messages.length - 1].id : 0;
  useEffect(() => {
    if (!newestMessageId) return;
    const t = setTimeout(() => {
      getJSON<QuestionCounts>("/api/questions/counts").then(setQuestionCounts).catch(() => {});
    }, 250);
    return () => clearTimeout(t);
  }, [newestMessageId]);

  const { me, from, names, decides, github } = useSender();
  const openQuestions = useCallback(() => {
    setView("dashboard");
    handleSelectSubTab("questions");
  }, []);
  const alerts = useDecisionAlerts(me ?? (from.trim() || null), names, decides || github.length > 0, newestMessageId, openQuestions);

  // 1s tick so "Xs ago" ages stay live between polls.
  useEffect(() => {
    const t = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(t);
  }, []);

  // Live push via SSE; on each notification pull the new rows.
  useEffect(() => {
    const es = new EventSource("/api/stream");
    es.onopen = () => {
      setConnected(true);
      pullNew(); // whatever was posted while the stream was down
    };
    es.onerror = () => {
      setConnected(false);
      setSseReconnects((n) => n + 1);
    };
    es.onmessage = (event) => {
      setLastEventAt(Date.now());
      pullNew();
      try {
        const payload = JSON.parse(event.data) as { type?: string };
        if (payload.type === "agent_status") refreshAgents();
      } catch {
        /* keep-alive/non-JSON payloads carry no roster update */
      }
    };
    return () => es.close();
  }, [pullNew, refreshAgents]);

  // Append each successful metrics fetch to the trend buffer. The 4s guard dedupes the
  // double refresh that fires when a hidden tab becomes visible again (arm() runs once,
  // then the interval fires on schedule).
  useEffect(() => {
    if (!metrics) return;
    setMetricsHistory((h) => {
      const last = h[h.length - 1];
      const now = Date.now();
      if (last && now - last.t < 4000) return h;
      return [...h.slice(-239), { t: now, msgs5m: metrics.messages_last_5m, agents5m: metrics.active_agents_5m }];
    });
  }, [metrics]);

  const activeAgentsCount = useMemo(() => {
    return agents.filter((a) => {
      const ageSec = Math.floor((nowMs - new Date(a.last_heartbeat).getTime()) / 1000);
      return ageSec < ONLINE_WITHIN_SECS;
    }).length;
  }, [agents, nowMs]);

  const activeTasksCount = useMemo(() => {
    return tasks.filter((t) => ["active", "in_progress"].includes(t.status.toLowerCase())).length;
  }, [tasks]);

  const blockedTasksCount = useMemo(() => {
    return tasks.filter((t) => t.status.toLowerCase() === "blocked").length;
  }, [tasks]);

  // Agent panel: the roster is complete (include_stale); the visible trim is client-side
  // and labelled in the header, so "not shown" never reads as "not registered".
  const staleAgents = useMemo(() => splitRoster(roster).stale, [roster]);
  const rosterCohort = useMemo(() => {
    if (!showAllAgents) return agents;
    const staleByRecency = [...staleAgents].sort(
      (a, b) => new Date(b.last_heartbeat).getTime() - new Date(a.last_heartbeat).getTime()
    );
    return [...agents, ...staleByRecency];
  }, [showAllAgents, agents, staleAgents]);
  const workStatusCounts = useMemo(() => countWorkStatuses(rosterCohort), [rosterCohort]);
  const shownAgents = useMemo(
    () => filterByWorkStatus(rosterCohort, agentWorkFilter),
    [rosterCohort, agentWorkFilter],
  );

  return (
    <div className="wrap">
      <header>
        <h1>Covasant Partyline</h1>
        <nav className="view-tabs">
          <button type="button" className={view === "overview" ? "active" : ""} onClick={() => setView("overview")}>Overview</button>
          <button type="button" className={view === "docs" ? "active" : ""} onClick={() => setView("docs")}>Docs &amp; Architecture</button>
          <button type="button" className={view === "dashboard" ? "active" : ""} onClick={() => setView("dashboard")}>Dashboard</button>
          <button type="button" className={view === "connect" ? "active" : ""} onClick={() => setView("connect")}>Connect an agent</button>
        </nav>
        <div className="header-right">
          {view === "dashboard" && (
            <>
              {health?.version && (
                <span
                  className="muted build-badge"
                  title={[
                    `deployed build v${health.version}`,
                    health.build_timestamp && health.build_timestamp !== "dev" ? `stamped ${health.build_timestamp}` : null,
                    health.build_host ? `on ${health.build_host}` : null,
                    health.git_commit?.endsWith(".dirty") ? "dirty tree — deployed code may not match git" : null,
                  ].filter(Boolean).join(" · ")}
                >
                  v{health.version}
                  {health.git_commit && health.git_commit !== "unknown" && (
                    <>
                      {" @"}
                      <a
                        className={health.git_commit.endsWith(".dirty") ? "text-warn" : undefined}
                        href={`https://github.com/alanatcovasant/partyline/commit/${health.git_commit.replace(/\.dirty$/, "")}`}
                        target="_blank"
                        rel="noopener"
                      >
                        {health.git_commit}
                      </a>
                    </>
                  )}
                </span>
              )}
              <span className={connected ? "dot on" : "dot off"} />
              <span className="muted">{connected ? "live" : "disconnected"}</span>
              {alerts.available && (
                <button
                  type="button"
                  className="btn-tiny"
                  aria-pressed={alerts.on}
                  data-decision-alerts
                  onClick={() => void alerts.toggle()}
                  title="Show a browser notification when a new decision needs you, or a question about an issue assigned to you needs someone, while this page is open in a tab"
                >
                  {alerts.on ? "🔔 Decision alerts on" : "🔕 Decision alerts off"}
                </button>
              )}
              {alerts.problem && <span role="alert" className="compose-error">{alerts.problem}</span>}
              <label className="poll-select muted" title="How often the dashboard refreshes metrics/agents from the database. Messages still arrive live via SSE regardless. A slower interval (or Off) lowers database load.">
                refresh:{" "}
                <select
                  value={pollMs}
                  onChange={(e) => {
                    const v = Number(e.target.value);
                    setPollMs(v);
                    localStorage.setItem("partyline.pollMs", String(v));
                  }}
                >
                  <option value={5000}>5s</option>
                  <option value={15000}>15s</option>
                  <option value={30000}>30s</option>
                  <option value={60000}>60s</option>
                  <option value={0}>off (live only)</option>
                </select>
              </label>
            </>
          )}
          <a className="ext-dl" href="/skills/using-partyline.md" target="_blank" rel="noopener" title="How to use Partyline — the using-partyline skill (CLI-first usage, per-repo setup, and coordination protocol)">
            📖 How to use (skill)
          </a>
          <a className="ext-dl" href="/partyline-extension-latest.vsix" download title="Download the Covasant Partyline VS Code extension (.vsix)">
            ⬇ VS Code extension
          </a>
        </div>
      </header>

      {view === "overview" ? <Overview onNavigate={setView} /> :
       view === "docs" ? <DocsView onConnect={() => setView("connect")} /> :
       view === "connect" ? <ConnectAgent /> : <>
        {/* KPI Preview & Summary Ribbon */}
        <div className="kpi-ribbon" role="region" aria-label="System status summary">
          <button
            type="button"
            className={`kpi-card ${questionCounts.open ? "kpi-card-attention" : ""} ${subTab === "questions" ? "active" : ""}`}
            onClick={() => handleSelectSubTab("questions")}
            title="Answer the open questions"
          >
            <div className="kpi-label">❓ Questions</div>
            <div className="kpi-value">
              {questionCounts.open}
              <span className="kpi-denom"> to answer</span>
            </div>
            <div className="kpi-sub">
              {!questionCounts.open
                ? "nothing waiting"
                : questionCounts.needs_decision
                  ? `${questionCounts.needs_decision} need${questionCounts.needs_decision === 1 ? "s" : ""} a decision`
                  : `oldest ${age(questionCounts.oldest_open_at, nowMs)}`}
            </div>
          </button>

          <button
            type="button"
            className={`kpi-card ${subTab === "stream" ? "active" : ""}`}
            onClick={() => handleSelectSubTab("stream")}
            title="Switch to live message stream"
          >
            <div className="kpi-label">💬 Messages</div>
            <div className="kpi-value">
              {metrics ? metrics.messages_last_5m : messages.length}
              <span className="kpi-denom"> /5m</span>
              <Sparkline data={metricsHistory.map((s) => s.msgs5m)} />
            </div>
            <div className="kpi-sub">
              {metrics?.last_message_at
                ? `last ${fmtAge(Math.floor((nowMs - new Date(metrics.last_message_at).getTime()) / 1000))} · ${metrics.total_messages.toLocaleString()} total`
                : "live stream"}
            </div>
          </button>

          <button
            type="button"
            className={`kpi-card ${subTab === "fleet" ? "active" : ""}`}
            onClick={() => handleSelectSubTab("fleet")}
            title="Switch to active agents & claims"
          >
            <div className="kpi-label">👥 Agents</div>
            <div className="kpi-value">
              <span className={activeAgentsCount > 0 ? "text-success" : ""}>{activeAgentsCount}</span>
              <span className="kpi-denom"> / {agents.length}</span>
              <Sparkline data={metricsHistory.map((s) => s.agents5m)} />
            </div>
            <div className="kpi-sub">
              {diag && diag.stale_agents > 0 ? `${diag.stale_agents} stale` : "online now"}
            </div>
          </button>

          <button
            type="button"
            className={`kpi-card ${subTab === "fleet" ? "active" : ""}`}
            onClick={() => handleSelectSubTab("fleet")}
            title="Switch to active territory claims"
          >
            <div className="kpi-label">🔒 Claims</div>
            <div className="kpi-value">{claims.length}</div>
            <div className="kpi-sub">{claims.length === 1 ? "1 active claim" : `${claims.length} active leases`}</div>
          </button>

          <button
            type="button"
            className={`kpi-card ${subTab === "tasks" ? "active" : ""}`}
            onClick={() => handleSelectSubTab("tasks")}
            title="Switch to folder progress and backlog"
          >
            <div className="kpi-label">📋 Tasks</div>
            <div className="kpi-value">
              <span className={activeTasksCount > 0 ? "text-accent" : ""}>{activeTasksCount}</span>
              <span className="kpi-denom"> / {tasks.length}</span>
            </div>
            <div className="kpi-sub">
              {blockedTasksCount > 0 ? `${blockedTasksCount} blocked` : `${tasks.filter(t => t.status === "queued").length} queued`}
            </div>
          </button>

          <button
            type="button"
            className={`kpi-card kpi-card-vq ${subTab === "vq" ? "active" : ""}`}
            onClick={() => handleSelectSubTab("vq")}
            title="Switch to validation queue"
          >
            <div className="kpi-label">
              <span>🧪 Validation</span>
              <span className="kpi-label-badge">{vqCounts.total}</span>
            </div>
            <div className="kpi-vq-metrics">
              <span className="kpi-vq-stat kpi-vq-valid" title={`${vqCounts.validated} verified executed passes`}>
                <span className="kpi-vq-icon">✓</span>
                <b>{vqCounts.validated}</b>
                <small>pass</small>
              </span>
              {vqCounts.failed > 0 && (
                <span className="kpi-vq-stat kpi-vq-fail" title={`${vqCounts.failed} execution failures (exit code 1)`}>
                  <span className="kpi-vq-icon">✕</span>
                  <b>{vqCounts.failed}</b>
                  <small>fail</small>
                </span>
              )}
              {vqCounts.inconclusive > 0 && (
                <span className="kpi-vq-stat kpi-vq-inconcl" title={`${vqCounts.inconclusive} inconclusive or timed out runs (exit code 2)`}>
                  <span className="kpi-vq-icon">?</span>
                  <b>{vqCounts.inconclusive}</b>
                  <small>inc</small>
                </span>
              )}
            </div>
            <div className="kpi-sub kpi-vq-sub">
              <span>{vqCounts.pending} pend</span>
              <span>·</span>
              <span title={`${vqCounts.self_reported} self-reported (unverified) passes`}>{vqCounts.self_reported} self-rep</span>
            </div>
          </button>

          <button
            type="button"
            className={`kpi-card ${subTab === "diag" ? "active" : ""}`}
            onClick={() => handleSelectSubTab("diag")}
            title="Switch to metrics and diagnostics"
          >
            <div className="kpi-label">🩺 Health</div>
            <div className="kpi-value">
              <span className={`dot ${connected ? "on" : "off"}`} style={{ marginRight: "0.3rem" }} />
              {connected ? "Live" : "Warn"}
            </div>
            <div className="kpi-sub">
              {metrics?.sse_subscribers !== undefined ? `${metrics.sse_subscribers} SSE subs` : (health?.db_configured ? "DB ok" : "DB pending")}
            </div>
          </button>
        </div>

        {/* Sub-Navigation Tabs */}
        <div className="sub-tabs-bar">
          <nav className="sub-tabs" aria-label="Dashboard views">
            <button
              type="button"
              className={subTab === "stream" ? "active" : ""}
              onClick={() => handleSelectSubTab("stream")}
            >
              💬 Stream &amp; Messages
            </button>
            <button
              type="button"
              className={subTab === "questions" ? "active" : ""}
              onClick={() => handleSelectSubTab("questions")}
            >
              ❓ Questions
              {questionCounts.open > 0 && (
                <span className="tab-badge tab-badge-warn" title={`${questionCounts.open} waiting for an answer`}>
                  {questionCounts.open} open
                </span>
              )}
            </button>
            <button
              type="button"
              className={subTab === "sprint" ? "active" : ""}
              onClick={() => handleSelectSubTab("sprint")}
            >
              🏃 Sprint Ledger
            </button>
            <button
              type="button"
              className={subTab === "admin" ? "active" : ""}
              onClick={() => handleSelectSubTab("admin")}
            >
              ⚙️ Sprint Admin
            </button>
            <button
              type="button"
              className={subTab === "tasks" ? "active" : ""}
              onClick={() => handleSelectSubTab("tasks")}
            >
              📋 Folder Progress &amp; Backlog {activeTasksCount > 0 && <span className="tab-badge">{activeTasksCount}</span>}
            </button>
            <button
              type="button"
              className={subTab === "vq" ? "active" : ""}
              onClick={() => handleSelectSubTab("vq")}
            >
              🧪 Validation Queue
              {vqCounts.failed > 0 && (
                <span className="tab-badge tab-badge-danger" title={`${vqCounts.failed} failed items`}>
                  {vqCounts.failed} fail
                </span>
              )}
              {vqCounts.inconclusive > 0 && (
                <span className="tab-badge tab-badge-warn" title={`${vqCounts.inconclusive} inconclusive items`}>
                  {vqCounts.inconclusive} inc
                </span>
              )}
              {vqCounts.pending > 0 && (
                <span className="tab-badge" title={`${vqCounts.pending} pending items`}>
                  {vqCounts.pending} pend
                </span>
              )}
            </button>
            <button
              type="button"
              className={subTab === "fleet" ? "active" : ""}
              onClick={() => handleSelectSubTab("fleet")}
            >
              👥 Fleet &amp; Claims {claims.length > 0 && <span className="tab-badge">{claims.length}</span>}
            </button>
            <button
              type="button"
              className={subTab === "diag" ? "active" : ""}
              onClick={() => handleSelectSubTab("diag")}
            >
              📊 Diagnostics &amp; Metrics
            </button>
            <button
              type="button"
              className={subTab === "standup" ? "active" : ""}
              onClick={() => handleSelectSubTab("standup")}
            >
              🗓️ Standup
            </button>
            <button type="button" className={subTab === "roles" ? "active" : ""} onClick={() => handleSelectSubTab("roles")}>
              🔑 Roles
            </button>
            <button type="button" className={subTab === "settings" ? "active" : ""} onClick={() => handleSelectSubTab("settings")}>
              Settings
            </button>
          </nav>
        </div>

        {/* Focused Tab Content */}
        {subTab === "stream" && (
          <MessageStream agents={agents} messages={messages} />
        )}

        {subTab === "questions" && (
          <Questions agents={agents.map((a) => a.agent_id)} newestMessageId={newestMessageId} />
        )}

        {subTab === "sprint" && (
          <SprintLedger
            onEditSprint={(n) => {
              setAdminSprint(n);
              handleSelectSubTab("admin");
            }}
          />
        )}
        {subTab === "admin" && (
          <AdminPage
            agents={agents.map((a) => a.agent_id)}
            newestMessageId={newestMessageId}
            initialSprint={adminSprint}
          />
        )}

        {subTab === "roles" && (
          <AdminPage
            agents={agents.map((a) => a.agent_id)}
            newestMessageId={newestMessageId}
            initialSprint={adminSprint}
            initialSection="roles"
          />
        )}

        {subTab === "settings" && (
          <AdminPage
            agents={agents.map((a) => a.agent_id)}
            newestMessageId={newestMessageId}
            initialSprint={adminSprint}
            initialSection="settings"
          />
        )}

        {subTab === "standup" && (
          <StandupView />
        )}

        {subTab === "tasks" && (
          <ProgressBoard
            tasks={tasks}
            error={progressError}
            loading={progressLoading}
            onRefresh={refreshProgress}
            agents={agents.map((a) => a.agent_id)}
            onChange={refreshProgress}
          />
        )}

        {subTab === "vq" && (
          <ValidationQueue onCountChange={setVqCounts} />
        )}

        {subTab === "fleet" && (
          <div className="fleet-grid">
            <section>
              <h2>
                {showAllAgents ? `Registered agents (${roster.length})` : `Active agents (${agents.length})`}
                {!!staleAgents.length && (
                  <span className="muted">
                    {showAllAgents
                      ? ` · ${agents.length} active, ${staleAgents.length} stale`
                      : ` · ${roster.length} registered — ${staleAgents.length} stale hidden`}
                  </span>
                )}
                {!!staleAgents.length && (
                  <button
                    type="button"
                    className="link"
                    onClick={() => setShowAllAgents(!showAllAgents)}
                    title={showAllAgents ? "Show only agents active within the server window" : "Show every registered agent, stale ones dimmed"}
                  >
                    {showAllAgents ? "active only" : "show all"}
                  </button>
                )}
              </h2>
              <div
                className="agent-work-filters"
                aria-label="Filter agents by declared work status"
                title={workStatusCounts.undeclared ? `${workStatusCounts.undeclared} agent(s) have not declared a work status` : "Filter by declared work status"}
              >
                <button
                  type="button"
                  className={`badge-pill agent-work-filter ${agentWorkFilter === "all" ? "active" : ""}`}
                  onClick={() => setAgentWorkFilter("all")}
                >
                  All ({rosterCohort.length})
                </button>
                <button
                  type="button"
                  className={`badge-pill agent-work-filter pill-valid ${agentWorkFilter === "available" ? "active" : ""}`}
                  onClick={() => setAgentWorkFilter("available")}
                >
                  Available ({workStatusCounts.available})
                </button>
                <button
                  type="button"
                  className={`badge-pill agent-work-filter pill-inconcl ${agentWorkFilter === "busy" ? "active" : ""}`}
                  onClick={() => setAgentWorkFilter("busy")}
                >
                  Busy ({workStatusCounts.busy})
                </button>
                <button
                  type="button"
                  className={`badge-pill agent-work-filter pill-fail ${agentWorkFilter === "blocked" ? "active" : ""}`}
                  onClick={() => setAgentWorkFilter("blocked")}
                >
                  Blocked ({workStatusCounts.blocked})
                </button>
              </div>
              <table className="agent-grid">
                <thead>
                  <tr>
                    <th aria-label="online" />
                    <th>Agent</th>
                    <th>Last status</th>
                    <th>When</th>
                  </tr>
                </thead>
                <tbody>
                  {shownAgents.map((a) => {
                    const ageSec = Math.floor((nowMs - new Date(a.last_heartbeat).getTime()) / 1000);
                    const online = ageSec < ONLINE_WITHIN_SECS;
                    const agentWatches = subscriptions.filter((s) => s.agent_id === a.agent_id);
                    const declaredWorkStatus =
                      a.work_status === "available" || a.work_status === "busy" ||
                      a.work_status === "blocked" || a.work_status === "away"
                        ? a.work_status
                        : null;
                    const workStatusLabel = declaredWorkStatus || "undeclared";
                    const workIssueHref = workStatusIssueHref(a.work_status_issue_ref);
                    return (
                      <tr key={a.agent_id} className={a.status === "stale" ? "stale" : undefined}>
                        <td>
                          <span
                            className={online ? "dot on" : "dot off"}
                            title={online ? "online" : `offline — last seen ${fmtAge(ageSec)}`}
                          />
                        </td>
                        <td>
                          <b>{a.agent_id}</b>
                          {a.reading && (
                            <span
                              className="chip-reading"
                              title={`reading — read cursor moved ${a.read_age_seconds != null ? fmtAge(a.read_age_seconds) + " ago" : "recently"}`}
                            >
                              reading
                            </span>
                          )}
                          <span
                            className={`work-pill work-${workStatusLabel}`}
                            title={[
                              `${workStatusLabel} work status`,
                              a.work_status_note ? `note: ${a.work_status_note}` : null,
                              a.work_status_issue_ref ? `issue: ${a.work_status_issue_ref}` : null,
                              a.work_status_updated_at ? `updated ${new Date(a.work_status_updated_at).toLocaleString()}` : "never declared",
                            ].filter(Boolean).join(" · ")}
                          >
                            {workStatusLabel}
                          </span>
                          {a.repo && (
                            <span className="muted"> {a.repo}{a.branch ? `@${a.branch}` : ""}</span>
                          )}
                          {(a.harness || a.model) && (
                            <div className="muted" title="harness / model">
                              {[a.harness, a.model].filter(Boolean).join(" · ")}
                            </div>
                          )}
                          {(a.work_status_note || a.work_status_issue_ref) && (
                            <div className="work-status-detail">
                              {a.work_status_issue_ref && (
                                workIssueHref ? (
                                  <a href={workIssueHref} target="_blank" rel="noopener">
                                    {a.work_status_issue_ref}
                                  </a>
                                ) : <code>{a.work_status_issue_ref}</code>
                              )}
                              {a.work_status_note && <span>{a.work_status_note}</span>}
                            </div>
                          )}
                          {a.quota_summary && (
                            <div
                              className="muted"
                              title={a.quota_at
                                ? `AI-subscription quota — reported ${new Date(a.quota_at).toLocaleString()}`
                                : "AI-subscription quota (reported)"}
                            >
                              ⛁ {a.quota_summary}
                            </div>
                          )}
                          {agentWatches.length > 0 && (
                            <div className="agent-watches">
                              {agentWatches.map((w) => {
                                const f = fmtFilter(w.filter);
                                return (
                                  <span
                                    key={w.id}
                                    className="chip-waiting"
                                    title={w.note ? `${w.event_type} (${f || "any"}) — ${w.note}` : `${w.event_type} (${f || "any"})`}
                                  >
                                    ⏳ {w.event_type}{f ? ` (${f})` : ""}
                                  </span>
                                );
                              })}
                            </div>
                          )}
                        </td>
                        <td>
                          {a.last_status
                            ? <code title={a.last_status}>{a.last_status}</code>
                            : <span className="muted">—</span>}
                        </td>
                        <td>
                          <time title={a.last_status_at ? new Date(a.last_status_at).toLocaleString() : undefined}>
                            {a.last_status_at
                              ? fmtAge(Math.floor((nowMs - new Date(a.last_status_at).getTime()) / 1000))
                              : "—"}
                          </time>
                        </td>
                      </tr>
                    );
                  })}
                  {!shownAgents.length && (
                    <tr><td colSpan={4} className="muted">
                      {agentWorkFilter !== "all"
                        ? `No agents currently declared ${agentWorkFilter}.`
                        : showAllAgents ? "None registered." : "None active."}
                    </td></tr>
                  )}
                </tbody>
              </table>
            </section>

            <section>
              <h2>Active claims ({claims.length})</h2>
              <ClaimTerritory claims={claims} />
            </section>

            <section>
              <h2>Seats ({seats.length})</h2>
              <table className="agent-grid">
                <thead>
                  <tr>
                    <th>Seat</th>
                    <th>Working on</th>
                    <th>Status</th>
                    <th>Updated</th>
                  </tr>
                </thead>
                <tbody>
                  {seats.map((s) => (
                    <tr key={s.seat_id}>
                      <td>
                        <b>{s.seat_id}</b>
                        {s.seat_id !== s.agent_id && <span className="muted"> · {s.agent_id}</span>}
                      </td>
                      <td>
                        {s.issue_ref ? <code>{s.issue_ref}</code> : <span className="muted">—</span>}
                        {s.repo && <span className="muted"> {s.repo}{s.branch ? `@${s.branch}` : ""}</span>}
                      </td>
                      <td><span className="muted">{s.status}</span></td>
                      <td>
                        <time title={new Date(s.updated_at).toLocaleString()}>
                          {fmtAge(Math.floor((nowMs - new Date(s.updated_at).getTime()) / 1000))}
                        </time>
                      </td>
                    </tr>
                  ))}
                  {!seats.length && (
                    <tr><td colSpan={4} className="muted">No seats declared yet — agents opt in by passing seat_id on post/claim/progress/sprint calls, or POST /api/seats.</td></tr>
                  )}
                </tbody>
              </table>
            </section>

            <section style={{ gridColumn: "1 / -1" }}>
              <h2>⏳ Active event watches ({subscriptions.length})</h2>
              {subscriptions.length === 0 ? (
                <p className="muted" style={{ margin: 0 }}>
                  No active event subscriptions. Agents can subscribe via <code>partyline subscribe deploy.completed --target dev-eastus2</code> or <code>partyline claim-issue ... --wait</code>.
                </p>
              ) : (
                <ul className="pills watch-list">
                  {subscriptions.map((s) => {
                    const f = fmtFilter(s.filter);
                    return (
                      <li key={s.id}>
                        <b>{s.agent_id}</b>
                        <span className="chip-waiting">{s.event_type}</span>
                        {f && <code>{f}</code>}
                        {s.note && <span className="muted">— {s.note}</span>}
                        <span className="muted" style={{ marginLeft: "auto", fontSize: "0.8em" }}>
                          {s.once ? "one-shot" : "recurring"} · expires {new Date(s.expires_at).toLocaleString()}
                        </span>
                        <button
                          type="button"
                          className="btn-tiny"
                          onClick={() => {
                            fetch(`/api/subscriptions/${encodeURIComponent(s.id)}?force=true`, { method: "DELETE" })
                              .then(() => setSubscriptions((prev) => prev.filter((x) => x.id !== s.id)))
                              .catch(() => {});
                          }}
                        >
                          Cancel
                        </button>
                      </li>
                    );
                  })}
                </ul>
              )}
            </section>
          </div>
        )}

        {subTab === "diag" && (
          <div className="diag-grid">
            <section className="metrics-panel">
              <h2>📊 Live Metrics</h2>
              <div className="kpi-fresh muted">
                {metricsAt
                  ? `updated ${fmtAge(Math.floor((nowMs - metricsAt) / 1000))}${pollMs <= 0 ? " — poll off, refresh manually" : ""}`
                  : "no sample yet"}
              </div>
              {metricsHistory.length > 1 && (
                <div className="metrics-trend" title="Message rate (5m window) and active agents, one point per poll">
                  <Sparkline data={metricsHistory.map((s) => s.msgs5m)} width={200} height={32} />
                  <span className="muted">msgs/5m trend ({metricsHistory.length} samples)</span>
                </div>
              )}
              {metrics ? (
                <dl className="metrics">
                  <dt>Msgs/min (5m avg)</dt>
                  <dd>{(metrics.messages_last_5m / 5).toFixed(1)}</dd>
                  <dt>Messages (1m)</dt>
                  <dd>{metrics.messages_last_1m}</dd>
                  <dt>Messages (5m)</dt>
                  <dd>{metrics.messages_last_5m}</dd>
                  <dt>Messages (1h)</dt>
                  <dd>{metrics.messages_last_1h.toLocaleString()}</dd>
                  <dt>Total messages</dt>
                  <dd>{metrics.total_messages.toLocaleString()}</dd>
                  <dt>Active agents (5m)</dt>
                  <dd>{metrics.active_agents_5m}</dd>
                  <dt>Active agents (1h)</dt>
                  <dd>{metrics.active_agents_1h}</dd>
                  <dt>Active claims</dt>
                  <dd>{metrics.active_claims}</dd>
                  <dt>SSE subscribers</dt>
                  <dd>{metrics.sse_subscribers}</dd>
                  <dt>Unique posters (1h)</dt>
                  <dd>{metrics.unique_posters_1h}</dd>
                  <dt>Last message</dt>
                  <dd>
                    {metrics.last_message_at
                      ? fmtAge(Math.floor((nowMs - new Date(metrics.last_message_at).getTime()) / 1000))
                      : "—"}
                  </dd>
                </dl>
              ) : (
                <p className="muted">Loading…</p>
              )}
            </section>

            <section className="diag-panel">
              <h2>🩺 Diagnostics</h2>
              <dl className="metrics">
                <dt>App version</dt>
                <dd>{health?.version ? `v${health.version}` : "—"}</dd>
                <dt>Build</dt>
                <dd className="mono">
                  {health?.git_commit && health.git_commit !== "unknown"
                    ? <>{health.git_commit}{health.build_timestamp && health.build_timestamp !== "dev" ? ` (${health.build_timestamp})` : ""}</>
                    : "dev"}
                </dd>
                <dt>Stream</dt>
                <dd>
                  <span className={connected ? "dot on" : "dot off"} />{" "}
                  {connected ? "connected" : "disconnected"}
                </dd>
                <dt>Last SSE event</dt>
                <dd>{lastEventAt ? fmtAge(Math.floor((nowMs - lastEventAt) / 1000)) : "—"}</dd>
                <dt>SSE subscribers</dt>
                <dd>{metrics ? metrics.sse_subscribers : "—"}</dd>
                <dt>SSE reconnects</dt>
                <dd className={sseReconnects > 0 ? "warn" : undefined}>{sseReconnects}</dd>
                <dt>Database</dt>
                <dd className={health && !health.db_configured ? "warn" : undefined}>
                  {health ? (health.db_configured ? "configured ✓" : "not configured") : "—"}
                </dd>
                <dt>Agents active / total</dt>
                <dd className={diag && diag.active_agents === 0 ? "warn" : undefined}>
                  {diag ? `${diag.active_agents} / ${diag.total_agents}` : "—"}
                  {diag && diag.stale_agents > 0 ? ` (${diag.stale_agents} stale)` : ""}
                </dd>
                <dt>Newest heartbeat</dt>
                <dd>
                  {diag && diag.newest_heartbeat
                    ? fmtAge(Math.floor((nowMs - new Date(diag.newest_heartbeat).getTime()) / 1000))
                    : "—"}
                </dd>
              </dl>
              {diag && diag.stale_agents > 0 && (
                <details className="diag-stale">
                  <summary>{diag.stale_agents} stale agent(s)</summary>
                  <ul className="pills">
                    {diag.sampled_agents
                      .filter((a) => !a.is_active)
                      .map((a) => (
                        <li key={a.agent_id}>
                          <b>{a.agent_id}</b>
                          {tasks.filter(t => t.agent_id === a.agent_id && ["active", "blocked"].includes(t.status)).map(t =>
                            <div key={t.id}><a href={taskLink(t)}>Current task: {t.title}</a> <span className="muted">({t.folder})</span></div>)}
                          {a.repo && <span className="muted">{a.repo}</span>}
                          <time>{fmtAge(a.heartbeat_age_seconds)}</time>
                        </li>
                      ))}
                  </ul>
                </details>
              )}
            </section>
          </div>
        )}
      </>}
    </div>
  );
}
