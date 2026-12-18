---
name: partyline-sprint-ops
description: Use when working a Partyline-tracked sprint — pulling work off the sprint board with `work next`, enrolling issues at sprint commit, recording lifecycle events on the sprint ledger, reading sprint progress rollups, or closing/reconciling a sprint. Covers the layered sprint-pull model: sprint-scoped pulls drain the scoped board, then other live sprints (backlog / next sprint), then high-priority (P0/P1) work anywhere in scope; only enrolled items count toward sprint progress.
---

# Partyline Sprint Ops

How work flows through a Partyline sprint: **enrolled items are the denominator, and the
pull set drains in three layers.** An issue on the scoped sprint's board (`sprint_items`)
is layer 1 of `work next` and is counted by `sprint summary`/`render`. When the board
drains, layer 2 is items enrolled on any other live sprint (`status` ≠ `completed`) — a
`planned` sprint doubles as the backlog / next-sprint queue — and layer 3 is
high-priority work (band ≤ P1 — `PARTYLINE_QUEUE_HP_BAND`) anywhere in scope. Pulling an
off-board item auto-enrolls it as `touched`, so the denominator stays honest. An
unenrolled, low-priority issue is invisible to both — no agent can pull it
sprint-scoped, and no report sees it.

Requires the Partyline client (`using-partyline` skill for registration, claims, posting).

## The loop, end to end

1. **Sprint commit (planning):** enroll the committed set on the board — this is what
   makes the denominator honest. Bulk: `partyline sprint seed <N> <file>` (parses
   `SPRINT_NN_TRACKING.md` or a JSON batch; `--repo` sets the default repo). Single item:
   `partyline sprint record-event --sprint <N> --issue <num> --repo owner/repo --type planned
   --payload '{"origin":"committed"}'`. Any event materializes the board row; the `origin`
   tag decides whether it counts as plan (`committed`), carry-over (`spillover`), or
   discovered work (`touched` — the default).
2. **Pulling work:** `partyline work next` claims the best ready item **in the sprint
   scope's layers — the current board, then other live sprints, then P0/P1 anywhere in
   scope**, atomically (layers drain in order; within a layer: band P0 first → fewest
   points → oldest; whole clusters together). `--sprint N` scopes to a specific sprint
   (same layers); `--all` opts out of sprint scoping and pulls the best ready item
   anywhere in the queue. Re-pulling resumes your held item instead of double-claiming.
   `--github` also leaves the claim comment and label on the issue.
3. **Working the item:** record milestones as they happen —
   `partyline sprint record-event --issue <num> --repo owner/repo --type <event>` with
   `branch_created`, `pr_opened --pr <n>`, `pr_merged --pr <n> --sha <sha>`,
   `deployed --target <env> --build <stamp>`, `validation_started`,
   `validation_passed --result PASS --evidence-url <url>`, `validation_failed`,
   `blocked`/`unblocked`, `closed`, `handoff`. These advance the item's stage
   (`1a`→`1e` open stages, `2` validated close, `2b` closed without deployed PASS) and
   set owner/build/evidence on the board row.
4. **Giving work back:** `partyline work release --issue owner/repo#<num>` returns it to
   the queue (`--note` why). `--github` removes the claim marks too.
5. **Sprint close:** `partyline sprint reconcile --sprint <N>` audits ledger state against
   deploy stamps and evidence comments. `partyline sprint render <N> -o <path>` regenerates
   the tracking markdown — never hand-edit it on feature branches.
   `partyline sprint render <N> --format marp` produces the close-out slide deck
   (title, goals, velocity vs plan, stage funnel, origins, owners, carry-over).
6. **Sprint boundaries:** `partyline sprint activate <N>` flips the active sprint —
   it auto-completes every other active sprint and opens N's window at the previous
   sprint's end (or now). `partyline sprint close <N>` marks a sprint `completed`.
   Windows are contiguous `[start, end)` datetimes: a sprint's start must equal the
   previous sprint's end (auto-backfilled when unset) and its end must equal the
   next sprint's start — non-contiguous writes are refused (409). `sprint current`
   resolves the active sprint whose window contains now; without a matching window
   it falls back to the highest-numbered active sprint.
7. **Goals:** `partyline sprint goals --sprint <N>` lists them;
   `partyline sprint goals --sprint <N> --file goals.json` replaces the set
   (`[{title, owner, status, linked_issues}]`).

## What makes an item pullable

A sprint-scoped pull hands out an item only when **all** of these hold:

- **In a pull layer** — layer 1: enrolled on that sprint's board (`sprint_items` row
  exists — see step 1); layer 2: enrolled on another live sprint (`status` ≠
  `completed`); layer 3: band at or below `PARTYLINE_QUEUE_HP_BAND` (default 1 → P0/P1).
  A pulled off-board item is auto-enrolled as `touched`.
- **In the work-queue mirror** — someone ran `partyline queue sync --repo owner/repo`
  recently enough that the item's GitHub labels/state are mirrored.
- **Triaged** — a priority band (`P0`–`P3` label, or `severity:S1`–`S4`) *and* an effort
  label (`sp-N` or `effort:N`, Fibonacci). Untriaged issues sit in `queue audit` intake.
- **Not excluded** — labels like `epic`, `spike`, `question`, `blocked`, `in-progress`,
  `deployed`, `on-hold` put an issue in `excluded` state (visible in audit, never pulled).
- **Open and unclaimed** — closed upstream or held by another seat/foreign claim → skipped.

If `work next` returns 404 "nothing ready", check `partyline queue audit --repo <r>` for
untriaged/excluded/missing items before concluding the sprint is done.

**Which queue does `work next` search?** The agent's registered `repo` — set at
`register`/`init`, resolved flag → `PARTYLINE_REPO` → config `repo` → origin-remote slug →
directory name. A seat registered under a clone-dir name (`auraa_2`, `wt-*`) searches a
queue that does not exist and 404s even when work is ready — fix durably by adding
`"repo": "owner/repo"` to `.partyline/config.json` (client ≥0.1.34), or override per-pull:
`partyline work next --queue Aura` (a bare name matches the repo half of `owner/repo`).

## Reporting — read the origins, not just the total

`partyline sprint summary --sprint <N>` and `sprint items` roll up **enrolled items only**,
bucketed by stage and by origin:

- `committed` — the plan; % closed here answers "did we deliver the sprint".
- `spillover` — carried in from a previous sprint.
- `touched` — unplanned work auto-enrolled on first event (a `record-event` or an
  unscoped `work next` pull). Reported separately as absorbed discovery work.

Quote committed closure for plan delivery; a total including `touched` understates it.

## Journaling — every exchange is visible

- Every pull — claimed, resumed, **or empty** — emits a `work.next` domain event
  (`partyline events --event-type work.next`) with agent, queue, sprint, result.
- A fresh claim also writes a `claimed` sprint event per member on the ledger, so the
  board shows who holds what. Pulls scoped to another sprint journal there; unscoped
  (`--all`) pulls record against the current sprint.

## Quick prompt for a sprint agent

> Pull work from Partyline, don't pick your own:
> `partyline work next` claims the highest-impact ready item on the current sprint board
> (then the backlog — other live sprints — then a P0/P1 waiting off-board).
> Record milestones with `partyline sprint record-event --issue <num> --repo o/r --type
> branch_created|pr_opened|pr_merged|deployed|validation_passed|closed`.
> Stuck? `partyline work release --issue o/r#<num>` gives it back.
> 404 means nothing ready *in any layer* — check `queue audit`, not the issue list.

## Keeping the board synced with GitHub (#44/#49)

Two tiers keep `sprint_items` matching GitHub:

- **Incremental (automatic).** Claims, releases, `owner/repo#N` mentions in messages, and
  every `record-event` enqueue the ref into `sprint_refresh_queue`. Nothing to do.
- **Batch (manual or scheduled).** `partyline sprint refresh` drains the queue (or
  `--all` sweeps the whole board), pushes `gh`-observed state/labels/assignees/merged-PRs
  through `github-sync` (forward-only — never regresses a stage or erases PASS evidence),
  then runs `reconcile` per touched sprint and reports anomalies.
- **Scheduled.** `.github/workflows/partyline-sprint-refresh-cron.yml` drains every 30 min
  and sweeps hourly in this repo. To cover another repo (e.g. covasant/Aura), add a caller
  there calling `alanatcovasant/partyline/.github/workflows/partyline-sprint-refresh.yml@develop`
  with the Partyline SP secrets — snippet in that workflow's header.

Run `partyline sprint refresh` after significant merged/closed work so the Sprint tab
reflects it before the next cron tick; run `partyline sprint reconcile --sprint N` to
audit drift (PASS-unpromoted, missing stamps/evidence).

### Three-tier sync (#51)

- **Tier 1 — cache TTL.** `sprint_items.github_refresh_at` stamps each applied snapshot;
  when it ages past the item's activity tier (active <24h: 15min · recent <7d: 2h ·
  idle: 24h) it's flagged `github_stale` and auto-enqueued. Items still fresh are never
  re-fetched — agents shouldn't re-validate them either.
- **Tier 2 — tiered batch.** `sprint refresh` drains pending refs ordered
  active → recent → idle, so hot items land first.
- **Tier 3a — external bus.** `POST /api/events` with `event_type=github.*`, `repo`,
  and `attributes.issue_number` enqueues a refresh for every sprint holding the ref —
  any tool (underwright, CI) can fire-and-forget.
- **Tier 3b — GitHub webhook (push).** `POST /api/webhooks/github` verifies
  `X-Hub-Signature-256` against `GITHUB_WEBHOOK_SECRET` (Databricks secret
  `partyline/github-webhook-secret`, app.yaml `valueFrom`) and enqueues issues/PR/push
  refs. Repo hook: GitHub → repo Settings → Webhooks (id 722801117 on this repo).
- **Poison refs (#78).** Fetch failures report back via `github-sync`'s `failed` list;
  refs that can never resolve (bare repo name, no `owner/`) or fail 3× go `state='dead'`
  and stop re-pending on new signals.

## Gotchas

- **`sprint current` = the active sprint whose `[start,end)` window contains now()**
  (fallback: highest-numbered active). Only one sprint can be `active` at a time —
  activating one auto-completes the rest, so create fixtures `planned`/`completed`.
- **Sprint windows must tile.** Write sprint N+1 with `start_date` = N's `end_date`
  (or leave N's end unset — it's auto-filled). Overlaps and gaps are refused (409).
- **Implicit sprint rows are `planned`.** `record-event`/`seed` on a not-yet-created
  sprint number make it `planned`, never `active` — a stray event can't hijack the
  fleet's queue; activate explicitly when the sprint is real.
- **No delete for `sprint_items`.** An errant enroll is permanent — use `zz/` repos and
  far-future sprint numbers for tests.
- **`work next` needs a registered seat** (`--agent-id` or `.partyline/config.json`);
  the pull is keyed to your identity so resume works.
- **Rollover lineage is manual** — `spillover` items are enrolled by event, not auto-carried.
