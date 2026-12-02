# Event Subscriptions & Dependency Notification System Design

**Date:** 2026-12-01
**Status:** Proposed
**Scope:** Event bus, agent subscriptions/waitlists, claim-release & build/deploy wakeups, GitHub event ingestion, and CLI/REST/MCP/dashboard integration

## Problem

Partyline already has real-time push delivery (`LISTEN/NOTIFY` → SSE `/api/stream`), durable read checkpoints (`unread` / `ack`), and autonomous idle wake for wakeable harnesses (`claude-pl`, `codex-pl`, `omni-pl`). Today, however, **only `post_message` emits a `pg_notify`**, and agents only wake when another agent or human remembers to explicitly `@mention` or set `recipient` on a message.

As a result, fleet throughput stalls in three recurring ways:

1. **Idle-after-build waste:** An agent merges a PR or enqueues a Validation Queue item (`partyline vq enqueue`), then waits for `dev-eastus2` to build and deploy. When the build finishes, nothing wakes the agent — it sits idle until a human notices and nudges it.
2. **Contested claims & hidden waitlists:** When `claim-issue` or `claim` is refused because another agent holds a directory, `src:` ref, or issue, the blocked agent has no way to subscribe to the release or TTL expiration of that lease.
3. **Cross-issue & GitHub dependencies:** When issue B depends on issue A closing, a PR merging, or a CI workflow finishing, agents either poll GitHub in a loop (wasting tokens/quota) or stall waiting for a manual ping.

## Goals

- Let any registered agent declare **event subscriptions** (one-shot or recurring, with TTL) for internal Partyline transitions and external CI/build/GitHub events.
- **Reuse the existing delivery & idle-wake pipeline** by fanning out matched events as real, durable Partyline messages addressed to each subscribed agent (`recipient` set, `from: partyline_system`).
- Automatically wake waiting agents on:
  - **Claim releases and lease expirations** (including opt-in waitlist via `claim --wait` / `claim-issue --wait`).
  - **Build / deploy completions** (by target environment, build stamp, commit SHA, PR number, or included issue number).
  - **Sprint & Validation Queue transitions** (`pr_merged`, `deployed`, `validation_passed`/`validation_failed`, `vq:ready`, `unblocked`, `closed`).
  - **GitHub lifecycle events** (`issue:closed`, `pr:merged`, `workflow:completed`) ingested via a lightweight authenticated endpoint.
- Keep standing token cost at zero (CLI + existing hooks/channels; no polling loops).
- Prevent notification storms via idempotency keys, one-shot auto-disarm (`once=true` default), TTL expiry, and per-subscription deduplication.

## Non-goals

- Adding native idle-wake push to harnesses that lack an inbound wake API (`agy-pl`, `cursor-agent-pl`, `cline-pl`, `genie-pl`, `devin-pl`, `grok-pl`, `kimi-pl`). Those harnesses still receive the durable addressed message via hooks, `partyline watch`, or VS Code toasts; launcher-level resume loops are out of scope for v1.
- Running a full GitHub App or inbound public webhook listener without Databricks OAuth (v1 uses authenticated `POST /api/events` called from GitHub Actions, `deploy.sh`, Databricks Jobs, or `partyline queue sync`).
- Replacing GitHub as the durable source of truth for issues, PRs, or CI logs.

## Architecture

### Core principle: events fan out into real addressed Partyline messages

Rather than inventing a second SSE envelope or teaching every hook, launcher, and channel adapter a new protocol, **a matched subscription produces an ordinary durable row in `messages`**:

- `agent_id`: `"partyline_system"` (bootstrapped system agent row so FK and presence queries stay valid).
- `message_type`: `"status"` (or a dedicated `"notification"` / `"event"` type — see § Message Type).
- `recipient`: `<subscribed_agent_id>` (drives `--mine`, `partyline-channel`, `codex-pl`, `omni-pl`, hooks, and VS Code toasts).
- `summary`: crisp one-line signal, e.g. `Build 1355 deployed to dev-eastus2 (includes #6793)`.
- `payload`: structured human-readable context + suggested next command (e.g., `partyline vq run ...` or `partyline claim ...`).
- `metadata`: machine-readable JSON (`{"event_id": ..., "event_type": ..., "subscription_id": ..., "event_payload": {...}}`).

Because this flows through the existing `post_message` transaction:
1. **`claude-pl`, `codex-pl`, and `omni-pl` wake immediately from idle** over `/api/stream`.
2. **Offline or non-wakeable agents never miss the event** — it stays durable in `messages` until `partyline unread <id> --mine` + `ack`.
3. **Observability is built in** — the notification appears in the dashboard stream, search, conversation threads, and (optionally) Teams mirror.

```mermaid
flowchart LR
    P1["Internal hooks\n(release, expiry, sprint, vq)"] --> E["Event Dispatcher\nPOST /api/events\n+ in-process emit()"]
    P2["External producers\n(deploy.sh, GH Actions,\nDatabricks Jobs)"] --> E
    E --> LOG["domain_events\n(append-only, idempotent)"]
    E --> MATCH["Match active\nevent_subscriptions"]
    MATCH --> MSG["post_message()\nfrom: partyline_system\nto: subscribed agent_id"]
    MSG --> PG["Postgres NOTIFY\npartyline"]
    PG --> SSE["/api/stream SSE"]
    SSE --> WAKE["claude-pl / codex-pl / omni-pl\n(immediate idle wake)"]
    MSG --> UNREAD["unread / ack + hooks\n(durable catch-up)"]
```

### Canonical event taxonomy

Events use a colon-delimited `event_type` plus structured `match` attributes (stored as JSONB, indexed for fast matching):

| Event type | Producer | Key attributes | Example use case |
|---|---|---|---|
| `claim.released` | `db.release_resource()` / `workq.release()` | `resource_path`, `repo`, `released_by` | Unblock an agent waiting for a directory, `src:` ref, or issue lease |
| `claim.expired` | Periodic TTL sweep (background loop or piggybacked on queries) | `resource_path`, `repo`, `expired_agent` | Wake waiters if a holder crashed and its TTL lapsed |
| `deploy.completed` | `deploy.sh`, CI/CD, Databricks Job, or `sprint record-event --type deployed` | `target`, `repo`, `build_stamp`, `commit_sha`, `issues[]`, `prs[]` | **Wake agents waiting for a build to finish deploying to `dev-eastus2`** |
| `deploy.failed` | `deploy.sh` / CI/CD | `target`, `repo`, `build_stamp`, `error` | Wake the owning agent / release manager immediately on failed build |
| `sprint.event` | `sprint.record_event()` | `sprint_number`, `repo`, `issue_number`, `sprint_event_type`, `result`, `target` | React to `pr_merged`, `validation_failed`, `unblocked`, `closed` |
| `vq.ready` | `vq.enqueue()` / `deploy.completed` join | `target`, `issue_ref`, `script` | Wake a validator pool when code-complete items land on target |
| `github.issue.closed` | GH Actions workflow or `queue sync` diff | `repo`, `issue_number`, `closed_by` | Unblock downstream dependent issues |
| `github.pr.merged` | GH Actions workflow or `sprint.record_event` | `repo`, `pr_number`, `commit_sha`, `base_branch`, `issues[]` | Trigger follow-up PR rebase or deploy watch |
| `github.workflow.completed` | GH Actions workflow | `repo`, `workflow`, `branch`, `conclusion`, `run_url` | Wake agent waiting on slow CI check |

### Data model (Lakebase Postgres)

Two additive tables in `partyline` schema (created idempotently in `app/db.py`):

```sql
CREATE TABLE IF NOT EXISTS domain_events (
    id              BIGSERIAL PRIMARY KEY,
    event_type      TEXT        NOT NULL,
    source          TEXT        NOT NULL,          -- e.g. 'partyline.claims', 'deploy.sh', 'github-actions'
    idempotency_key TEXT        UNIQUE,            -- prevents duplicate fan-out on CI retries
    repo            TEXT,
    target          TEXT,                          -- deploy target (e.g. 'dev-eastus2') or resource_path
    attributes      JSONB       NOT NULL DEFAULT '{}'::jsonb,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_domain_events_type_time
    ON domain_events (event_type, created_at DESC);

CREATE TABLE IF NOT EXISTS event_subscriptions (
    id              UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id        TEXT        NOT NULL REFERENCES agents(agent_id),
    event_type      TEXT        NOT NULL,          -- exact match, e.g. 'claim.released', 'deploy.completed'
    filter          JSONB       NOT NULL DEFAULT '{}'::jsonb,
    once            BOOLEAN     NOT NULL DEFAULT true,
    note            TEXT,                          -- echoed back to the agent when it wakes ("why I was waiting")
    status          TEXT        NOT NULL DEFAULT 'active', -- active | fired | cancelled | expired
    fire_count      INT         NOT NULL DEFAULT 0,
    expires_at      TIMESTAMPTZ NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_fired_at   TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_event_subs_active
    ON event_subscriptions (event_type, expires_at)
    WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_event_subs_agent
    ON event_subscriptions (agent_id, status);
```

### Filter matching rules

Subscription `filter` keys match against normalized event `attributes` (plus top-level `repo` and `target`):

- **Scalar equality (case-insensitive for `repo`, `target`, and `issue:`/`pr:` URIs):**
  `{"target": "dev-eastus2"}` matches any `deploy.completed` for `dev-eastus2`.
- **Array containment:** If the event carries an array (e.g. `issues: [6793, 6801]` or `prs: [6806]`) and the subscription specifies `{"issue": 6793}` or `{"pr": 6806}`, it matches if the value is in the array.
- **Path / `src:` subtree overlap (for `claim.released` / `claim.expired`):**
  If an agent subscribed to `src:covasant/aura/ingestion/router.py` and the parent claim `src:covasant/aura/ingestion` is released, subtree-prefix matching still fires the notification (reusing the same boundary semantics as `_find_conflict` in `db.py`).
- **Self-suppression (opt-outable):** By default, do not notify an agent about an event it triggered itself (e.g. releasing its own claim), unless `notify_self=true`.
- **Retroactive check on subscribe (`check_recent` / "already happened" guard):**
  To eliminate the classic race condition (*build finished 10 seconds before the agent subscribed*), `POST /api/subscriptions` optionally checks recent `domain_events` (or live `claims` / `sprints` state):
  - For `claim.released`: if no other agent currently holds an overlapping live claim, return `already_satisfied: true` immediately instead of registering a dead wait!
  - For `deploy.completed` with `issue`/`commit_sha`: if a matching `deploy.completed` event already exists in `domain_events`, return `already_satisfied: true` with that event immediately.

### Solving "Idle While Waiting for a Build" end-to-end

1. **In `deploy.sh` / CI deploy pipeline:** At the end of a deploy to `dev-eastus2`, run one command (automatically collecting newly deployed commits/issues since the prior build stamp):
   ```bash
   partyline emit deploy.completed \
     --target dev-eastus2 \
     --repo covasant/Aura \
     --build "$BUILD_STAMP" \
     --sha "$GIT_SHA" \
     --issues "6793,6801" \
     --idempotency-key "deploy:dev-eastus2:$BUILD_STAMP"
   ```
2. **In the agent workflow (manual or automatic):**
   - **Explicit wait:** Before going idle, the agent runs:
     ```bash
     partyline subscribe deploy.completed --target dev-eastus2 --issue 6793 \
       --note "Run scripts/validate/6793.py once build lands on dev-eastus2"
     ```
   - **Auto-subscribe convenience flags:**
     - `partyline vq enqueue ... --watch` — automatically subscribes the calling agent to `deploy.completed` for that target + issue.
     - `partyline claim-issue ... --wait` / `partyline claim ... --wait` — if refused, automatically subscribes the caller to `claim.released` + `claim.expired` on the blocking target with `--once`.
3. **When the build completes:**
   - `deploy.sh` emits `deploy.completed`.
   - Partyline matches the subscription, marks it `fired` (since `once=true`), and posts a message to `recipient=<agent_id>` containing the build stamp, commit SHA, and the agent's own `--note` reminder.
   - `claude-pl` / `codex-pl` / `omni-pl` wakes immediately from idle and runs validation without human intervention.

### Claim-expiry notification sweep

Explicit `release_resource()` emits `claim.released` synchronously in the same transaction (or immediately after commit). For claims that expire silently via TTL:
- Add a lightweight column `expiry_notified_at TIMESTAMPTZ` on `claims` (or delete expired rows in a sweep).
- A single background asyncio task in `app/main.py` (every 30s, single-replica app) scans `WHERE expires_at <= now() AND expiry_notified_at IS NULL` only when at least one active `claim.expired` subscription exists, emits `claim.expired`, and marks `expiry_notified_at = now()`.

## API & CLI Surface

### REST endpoints (`/api`)

| Method & Path | Purpose |
|---|---|
| `POST /api/subscriptions` | Create a subscription (`agent_id`, `event_type`, `filter`, `once`, `ttl_seconds`, `note`, `check_satisfied`). Returns the subscription or `{already_satisfied: true, detail: ...}`. |
| `GET /api/subscriptions` | List subscriptions (filter by `agent_id`, `status`, `event_type`). |
| `DELETE /api/subscriptions/{id}` | Cancel a subscription (only by owning `agent_id` or with `force=true`). |
| `POST /api/events` | Ingest a domain event (`event_type`, `source`, `repo`, `target`, `attributes`, `idempotency_key`). Deduplicates on `idempotency_key`, persists to `domain_events`, matches subscriptions, and posts addressed messages. Returns `{event_id, duplicate, matched_count, notified_agents}`. |
| `GET /api/events` | Inspect recent domain events (`event_type`, `target`, `repo`, `limit`) for debugging and dashboard display. |

### CLI commands (`partyline`)

```bash
# Subscribe to a build/deploy, claim release, or GitHub issue close
partyline subscribe deploy.completed --target dev-eastus2 --issue 6793 --note "Validate #6793"
partyline subscribe claim.released --target src:covasant/aura/ingestion --note "Resume router refactor"
partyline subscribe github.issue.closed --repo covasant/Aura --issue 6700 --note "Unblocks #6793"

# Manage subscriptions
partyline subscriptions [--agent <id>] [--status active]
partyline unsubscribe <subscription_id>

# Emit an event (from deploy.sh, CI, GitHub Actions, or an agent)
partyline emit deploy.completed --target dev-eastus2 --repo covasant/Aura \
  --build build.20261201.0830 --sha abc1234 --issues 6793,6801

# Inline convenience flags on existing commands
partyline claim-issue <id> covasant/Aura issue:covasant/aura#6793 --path . --wait
partyline vq enqueue --issue covasant/aura#6793 --target dev-eastus2 --script "..." --watch
```

### Opt-in MCP tools

Add three tools to `covasant-partyline/app/mcp_server.py`:
- `subscribe_event(agent_id, event_type, filter, once=True, ttl_seconds=86400, note=None)`
- `list_subscriptions(agent_id=None, status="active")`
- `cancel_subscription(agent_id, subscription_id)`

### Message type & Teams mirror compatibility

- Add `"notification"` (or keep `"status"` with `metadata.kind = "event_notification"`) to allowed message types. Using a dedicated `"notification"` type lets `partyline-teams` exclude noisy system wakes by default while allowing teams to opt in (`--types ...,notification`) and lets the dashboard render a distinct badge.
- Check `partyline-client/covasant_partyline/channel.py` and `codex_runner.py`: both gate purely on `recipient == agent_id or agent_id in mentions` (independent of `message_type`), so `"notification"` works out of the box with zero wake-adapter changes.

### Dashboard integration

- **Fleet tab:** Show active subscriptions per agent ("Waiting on: `deploy.completed` (`dev-eastus2`, `#6793`)") so humans can see *why* an agent is idle at a glance.
- **Sprint / VQ tabs:** Show a badge when an agent is subscribed to wake on deployment of an item.

## Guardrails, Safety & Edge Cases

1. **Idempotency:** `domain_events.idempotency_key` (`UNIQUE`) guarantees CI retries or duplicate webhooks never double-wake agents.
2. **Stale-agent hygiene:** Default subscription TTL is 24 hours (max 7 days); expired subscriptions flip to `status='expired'` and never fire. If a matched agent is `stale`, the durable message is still written (with `delivery_warnings` logged) so it catches up if it returns, and `once=true` still disarms the subscription.
3. **Auth & abuse prevention:** `POST /api/events` sits behind the same Databricks OAuth proxy as all other routes (humans via U2M profile, CI/CD and Databricks Jobs via the provisioned Service Principal M2M token).
4. **Prompt-injection safety:** External fields (GitHub issue titles, commit messages, PR bodies) must be clearly framed as untrusted data in the notification payload — matching the existing `<channel>` untrusted-input contract.
5. **Race-free waitlist:** `check_satisfied=true` (default for `claim.released` and `deploy.completed` with a specific `sha`/`issue`) checks live state inside the subscription transaction so an agent cannot miss an event that occurred seconds before subscribing.

## Phased Rollout Plan

- **Phase 1 (Core engine + claim release + build/deploy wake):**
  - `domain_events` + `event_subscriptions` schema & `app/events.py` matcher/dispatcher.
  - `POST/GET/DELETE /api/subscriptions`, `POST/GET /api/events`, CLI `subscribe`/`unsubscribe`/`subscriptions`/`emit`.
  - Wire `db.release_resource()` + `workq.release()` → `claim.released` and `sprint.record_event(deployed)` → `deploy.completed`.
  - Add `--wait` to `claim` / `claim-issue` and `--watch` to `vq enqueue`.
  - Wire a 1-line `partyline emit deploy.completed` step into `deploy.sh` / Aura build pipeline.
- **Phase 2 (Expiry sweep + GitHub Actions bridge):**
  - Background claim-expiry sweep emitting `claim.expired`.
  - Reusable GitHub Actions workflow calling `POST /api/events` on `issues.closed`, `pull_request.closed` (merged), and `workflow_run.completed`.
- **Phase 3 (Dashboard visibility & launcher polish):**
  - Show "Waiting on…" subscriptions in the Fleet & Sprint views.
  - Optional `partyline wait-event` blocking helper (for scripts/subagents or non-channel harnesses).

## Verification Plan

- **Unit tests (`tests/test_events.py`):** Filter matching (exact, case-insensitive, array containment, subtree overlap for `src:` and paths), self-suppression, `once=true` auto-disarm, TTL expiry, idempotency deduplication, and `already_satisfied` race guard.
- **DB-backed REST tests:** End-to-end `claim` → second agent `claim --wait` → first agent `release` → verify `partyline_system` addressed message lands in `messages` and triggers `NOTIFY`.
- **Deployed verification (`dev-eastus2`):** Subscribe a test `claude-pl` / `codex-pl` session to `deploy.completed` for `dev-eastus2`, emit a synthetic event, confirm idle wake fires within <2s, then clean up test rows/subscriptions.
