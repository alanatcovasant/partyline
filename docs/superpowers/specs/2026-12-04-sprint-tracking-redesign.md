# Sprint Tracking & Validation Queue Redesign

**Status:** draft (for review)  
**Date:** 2026-12-04  
**Issue:** [alanatcovasant/partyline#47](https://github.com/alanatcovasant/partyline/issues/47)  
**Author:** alan_partyline_devin_1

## 1. Extensive review (current state)

### 1.1 Systems involved (two parallel ledgers + GitHub)

| System | Source of truth today | What it models |
|---|---|---|
| GitHub issues/PRs/labels | GitHub (durable) | issue existence, title/body, assignee, labels, open/closed, PR merge/close |
| Partyline sprint ledger (`sprints`/`sprint_events`/`sprint_items`) | Partyline Lakebase, append-only events → materialized row | sprint membership, origin, stage, points, owner, PRs, latest PASS/FAIL, build stamp, evidence URL |
| Partyline validation queue (`vq_items`/`vq_runs`/`vq_dispositions`) | Partyline Lakebase, append-only runs/dispositions | per (issue_ref,target) validation script, claim, executed/self-reported run, retire |
| Work queue (`work_items`) | GitHub mirror (sync) + live claims | triage/order/claim for new work (separate from sprint) |
| Sprint tab / VQ tab (SPA) | REST over above tables | projection for humans |

The same real-world fact is represented multiple times (GitHub labels `deployed`/`pending-deploy`, VQ run PASS, sprint event `deployed`/`validation_passed`, sprint item `latest_result`/stage). There is no single writer and no reconciliation, so they drift.

### 1.2 Sprint ledger — actual behavior (code-reviewed)

**Data model** (`covasant-partyline/app/db.py`): `sprint_items` keyed by `(sprint_number, repo, issue_number)` with `origin` (committed|spillover|touched), `stage` (1a/1b/1c/1d/1e/2/2b), `points`, `owner`, `validator_script`, `latest_result`, `latest_build_stamp`, `latest_evidence_url`, `prs[]`, `metadata`, `first/last_touched_at`. `sprint_events` is append-only (idempotency_key unique).

**Stage machine** (`app/sprint.py:record_event`):
- new item: default origin `touched`, stage `1d`; `deployed` → `1a`; `validation_passed|closed` → `2` only if PASS/validated else `2b`.
- existing item: `pr_merged` moves 1d/1c→1b; `deployed` moves 1d/1c/1b→1a; `validation_passed` sets result=PASS but **moves to stage 2 only when `payload.close=true`**; `validation_failed` sets FAIL (no stage move); `closed` → 2 if PASS/validated else 2b. `last_touched_at` updated on every event. Custom `payload.stage` overrides.

**Read path:** `list_items` is a plain SELECT ordered by `stage, issue_number` (lexical, not workflow rank). No GitHub join. `get_summary` counts by stage/origin. `render_markdown` emits a static report.

**Reconcile** (`reconcile`): audit-only, no mutation, no GitHub calls. Flags: deployed_missing_stamp, pre_deploy_with_stamp, pass_unpromoted, closed_without_pass, closed_missing_evidence_link.

**UI** (`client/src/SprintLedger.tsx`): renders API rows; client-side filters only. Before #44 the API/UI field names mismatched (owner/latest_result not surfaced as assignee/validation_result), so owner/evidence appeared blank. PR #34 (open) fixes stage order/labels; deployed UI may lag.

**Recent band-aids (2026-12-04, PR #46, deployed in combined build):** API field serialization; `sprint_refresh_queue` enqueued on claim/release/GH-issue mention; `POST /api/sprint/{n}/github-sync` projects GitHub snapshot (state/assignees/labels/merged PRs/closedAt) forward-only, preserves PASS/build evidence, updates only tracked items; `partyline sprint refresh` CLI + reusable cron workflow; UI “Refresh from GitHub” queues items; stage_name annotated `(PASS — awaiting GitHub closure)` for PASS outside 2/2b.

### 1.3 Validation queue — actual behavior

**Model** (`app/vq.py`): one item per `(issue_ref,target)`. State is *derived* from latest run + live claim + disposition (`_STATE_SQL`): retired > validated(executed exit 0) > self_reported(exit 0 not executed) > failed(1) > inconclusive(2) > claimed > pending. `executed` is a client-asserted label (CLI ran the script), not cryptographic proof. Dispositions pin to `last_run_id` so a newer run reopens. Only failed items require `--allow-failed` to retire; validated has nothing to retire.

**CLI** (`partyline-client/covasant_partyline/vq.py`): `enqueue` (optional script/proc/pr, `--watch` subscribes to deploy.completed), `next` claims oldest claimable (never-run / inconclusive / self-reported — NOT failed), `run` executes script and records executed run, `record` records self-reported result, `retire` disposes with reason+evidence URL.

**Gap:** VQ PASS does not drive sprint stage. Sprint validation_passed/close is a separate manual event. The same validation can be "validated" in VQ and "1a awaiting validation" in sprint (and was, repeatedly).

### 1.4 Observed failure modes (evidence)

1. **Validated-but-stuck (the 2026-12-04 grooming):** 90 items in 1a, 88 with build stamps, 64 with PRs, 12 PASS+evidence, 16 PASS without evidence. 34 PASS-stuck across 1a/1b/1d. Post-grooming: 1a count=80, PASS+evidence in 1a=0 (14 promoted to stage 2), 16 PASS-no-evidence remain in 1a; 97 total PASS-no-evidence across all stages. `validation_passed` recorded PASS but did not advance stage (payload.close missing) → agents see "needs validation" and rework. 11/12 sampled PASS+evidence 1a items were OPEN on GitHub, 1 CLOSED (#6098) — i.e. validation done, GitHub closure lagging, ledger showed "awaiting validation".
2. **False PASS / no evidence:** 20 items with PASS but no evidence URL/build (e.g. #1117, #3987, #2571, #2912) — not promotable; truth unknown. Post-grooming: 16 PASS-no-evidence remain in 1a; 97 total across all stages.
3. **GitHub/ledger drift:** #3386 CLOSED on GitHub but 1a stale owner in ledger; #3462 assigned on GitHub but rendered unassigned due to field mismatch; 1379 closed on GitHub but 2b no result.
4. **Identity split:** repo org-move/case produced duplicate sprint rows (#31 under both `alanatcovasant/partyline` and `covasant/Aura`).
5. **Stage semantics confusion:** backend 1a="Deployed, awaiting validation" but UI labeled 1a as "Filed/Assigned" (PR #34 open); lexical stage sort, not workflow rank.
6. **Admission ambiguity:** `record_event` auto-creates a `touched`/1d item for any event; "touched" mixes "agent mentioned it" with "actually in sprint scope". Work queue/sprint/VQ are disconnected.
7. **No single definition of "done":** merged? deployed? PASS? PASS+evidence? GitHub closed? closed-without-PASS? Different parts of the system answer differently.

### 1.5 Constraints / non-goals

- GitHub remains the durable issue record (AGENTS.md). Partyline is operational ledger + coordination.
- No manual infra steps; Databricks/Lakebase only (per project rules).
- Do not break existing event/CLI contracts without migration.
- Must not make agents re-do validated work because of representation.

## 2. Design principles

1. **One fact, one writer, one meaning.** Each fact (merged, deployed, validated PASS, closed) has a canonical source and a single representation.
2. **Separate axes; do not overload "stage".** Delivery, validation, and closure are different things.
3. **Admission is explicit.** "Mentioned" is not "in the sprint". Sprint scope is a deliberate act with required metadata.
4. **Evidence-gated promotion.** No PASS without evidence; no "done" without PASS+evidence on a deployed build; no silent closure.
5. **GitHub is authoritative for GitHub facts.** Assignee/title/open-closed come from GitHub; we project them, we don't invent them.
6. **Derived views, auditable events.** Materialized state is a projection of append-only events/snapshots; reconcile detects drift but does not silently rewrite truth.
7. **Make waste visible.** The board must distinguish "needs validation" from "validated, awaiting closure" from "failed" from "bad/missing evidence".

## 3. Proposed model

### 3.1 Sprint membership (explicit admission)

A work item is "in sprint S" only when it has a `sprint_items` row with an explicit `origin` and admission record. Admission sources:

| Origin | Meaning | How admitted | Required |
|---|---|---|---|
| `committed` | planned scope for this sprint | `sprint seed` / plan import / explicit `sprint add --origin committed` | issue ref (repo#n), title, points (or explicit 0), owner optional |
| `spillover` | carried from prior sprint | `sprint seed` / explicit add with origin spillover + `carried_from_sprint` | issue ref, carried_from |
| `touched` | unplanned work actually performed this sprint | **explicit** `sprint admit --origin touched` OR automatic promotion from an "observed" signal (see below) with a recorded reason | issue ref, reason, actor |

**Observed (not admitted) signals** — do NOT create sprint scope by themselves:
- claim/release/mention of an issue ref (refresh queue signal) — records an observation and enqueues refresh; may *suggest* admission.
- a PR merged referencing an issue not in the sprint — records observation, surfaces as "unplanned work observed, not in sprint" for triage.

**Rule:** auto-creation on arbitrary `record_event` for an unknown issue becomes `observed`, not `touched` admission, unless the event is an explicit admission or carries `payload.admit=true` with origin/reason. (Migration: existing `touched` rows keep origin but gain `admission=legacy` metadata.)

**Admission API/CLI:** `POST /api/sprint/{n}/items` (or `sprint add`) with origin+reason; rejects duplicates; canonicalizes repo. `sprint admit` promotes an observed ref.

### 3.2 Separate axes (replace overloaded stage)

Keep a materialized projection, but compute it from three axes. Store the axes; derive the board column.

**A. Delivery axis** (`delivery_state`): `planned` | `in_progress` | `pr_open` | `merged` | `deployed` | `n/a`
- evidence: branch/claim (in_progress), PR ref (pr_open/merged), build stamp+target (deployed).

**B. Validation axis** (`validation_state`): `not_required` | `needed` | `queued` | `running` | `pass` | `fail` | `inconclusive`
- evidence: validator script/command, executed run id, result, evidence URL/comment, build stamp validated against.
- PASS requires: evidence URL (or structured evidence) AND (executed run OR explicit human attestation with evidence). Self-reported PASS is allowed only as `self_reported` (never counted as validated-done).

**C. Closure axis** (`closure_state`): `open` | `closed_done` | `closed_not_done`
- evidence: GitHub closedAt/state + reason/labels; `closed_done` requires validation PASS evidence; otherwise `closed_not_done` (2b equivalent).

**Derived board column** (single displayed status, deterministic):
- `closed_done` + pass+evidence → **Done (validated & closed)**
- `closed_not_done` → **Closed (not validated)**
- pass+evidence + open → **Validated (PASS) — awaiting GitHub closure** (NOT "needs validation")
- fail → **Validation failed**
- inconclusive/self_reported/queued/running/needed → **Needs validation** (with substatus)
- deployed + not validated → **Deployed, needs validation**
- merged + not deployed → **Merged, needs deploy**
- pr_open → **PR open**
- in_progress → **In progress**
- planned → **Planned**

This makes the "1a but PASS" case impossible to misread.

### 3.3 "Done / finished / closed" definitions (explicit)

- **Validated (technical finish):** `validation_state=pass` with evidence URL and build/target context. Means "the fix works on the deployed build". Does NOT require GitHub closed.
- **Closed (GitHub):** GitHub issue state closed. Durable record; may be done or not-done.
- **Done (sprint-complete):** GitHub closed AND validated PASS with evidence. This is the only state that counts as validated closure / stage 2.
- **Closed not done (2b):** GitHub closed without PASS evidence (duplicate, wontfix, admin close, superseded). Counted separately, never as validated.
- **Not finished:** anything else, including merged-only, deployed-only, self-reported PASS, PASS without evidence, FAIL.

Rule: agents must not revalidate items in `Validated (PASS) — awaiting GitHub closure` unless evidence is invalidated or a new build requires revalidation; they may close GitHub.

### 3.4 Evidence rules (enforced)

- `validation_passed` event / VQ PASS promoting sprint: requires `evidence_url` (http/https) and SHOULD carry `build_stamp` + `target`. Without evidence URL → record as self_reported/needs-evidence, not PASS.
- `deployed` event: requires `build_stamp` (or build id) and `target`.
- Promotion to Done: requires PASS evidence + (GitHub closed OR explicit close event carrying closure evidence).
- `validation_failed`: requires evidence/output reference; moves validation_state to fail, does not close.
- Reconcile flags: PASS without evidence, Done without PASS evidence, deployed without build stamp, GitHub closed but ledger not closed, ledger Done but GitHub open (warn), duplicate identity.

### 3.5 Source of truth & sync contract

| Fact | Authoritative source | Projected into | Sync |
|---|---|---|---|
| issue exists/title/body/labels/assignees/open-closed | GitHub | sprint_items (github_* metadata, assignee, closure_state) | signal-driven refresh queue + periodic cron (reusable workflow) + manual `sprint refresh` |
| sprint membership/origin/points | Partyline (admission event) | sprint_items | explicit only |
| PR merged/number | GitHub (preferred) / event | sprint_items.prs, delivery_state | refresh + event |
| deployed build/target | deploy event / CI signal | sprint_items build/target, delivery_state | event (`record-event` / emit) |
| validation result/evidence | VQ executed run or validation event with evidence | sprint_items validation fields | event + optional VQ->sprint bridge |
| closure decision | GitHub closed + PASS evidence rule | closure_state/board column | refresh + event |

**Sync semantics (already partly built in #46, extend):** forward-only for delivery/closure evidence; never regress stage/validation PASS; never erase PASS evidence/build; mark queue row done; idempotent. Add: GitHub-closed + PASS+evidence => Done; GitHub-closed + no PASS => closed_not_done; GitHub-open + PASS+evidence => validated-awaiting-closure (not "needs validation").

### 3.6 VQ ↔ sprint unification

- VQ remains the execution ledger for "run script, capture exit code" (good as-is).
- Add a bridge: when a VQ run is recorded as executed PASS (exit 0) for an issue_ref/target that maps to a sprint item, emit/record a sprint validation signal carrying evidence (run id, commit, target, output tail ref) — but do NOT auto-close. Self-reported PASS stays self_reported.
- Sprint board reads validation_state from sprint projection (which may be fed by VQ bridge or manual validation_passed event). One place to look.
- `vq next` / retire stay; `sprint refresh` and board show VQ state.

### 3.7 API / CLI / UI changes (incremental)

1. **Now (low-risk, no schema break):** keep `stage` but fix semantics + labels + sort by workflow rank; keep #46 sync; add "Validated (PASS) — awaiting closure" rendering (done); make reconcile flag PASS-without-evidence and GitHub-closed-vs-ledger mismatches.
2. **Next:** admission endpoint/CLI (`sprint add/admit`), stop auto-creating `touched` on arbitrary events (or gate behind `admit=true`); add `origin`/admission metadata.
3. **Next:** add explicit `delivery_state/validation_state/closure_state` columns (or derive in view) and migrate stage to a derived column; backfill from existing rows.
4. **Next:** VQ->sprint bridge on executed PASS; require evidence_url on validation_passed promotion.
5. **UI:** show delivery/validation/closure badges + evidence links; filter by "needs validation", "validated awaiting closure", "closed not validated", "missing evidence"; sort by workflow rank.

### 3.8 Migration / backfill

- Dedupe repo identities (already supported by `repo_identity` migration) across all sprints.
- Backfill: for rows with PASS+evidence and GitHub closed => Done; PASS+evidence and GitHub open => validated-awaiting-closure; PASS without evidence => needs-evidence (do not count as pass).
- Recompute stage from axes for all rows; snapshot before/after.
- Mark auto-created `touched` rows as `admission=legacy_observed` for review.

### 3.9 Risks

- Over-strict evidence rules block legitimate closures → allow explicit `closed_not_done` with reason.
- Auto-admission removal breaks existing agent workflows → keep backward compat, log warnings, then enforce.
- GitHub API rate limits on bulk refresh → queue + batched refresh + ETag/conditional; only refresh tracked/admitted items.
- VQ bridge double-counting → idempotency key per (sprint,item,run_id).

## 4. Review checklist (for this design)

- [ ] Product/ops agrees on "in sprint" admission rule.
- [ ] "Done" definition agreed (PASS+evidence+GitHub closed).
- [ ] PASS-without-evidence policy agreed (downgrade vs flag).
- [ ] VQ self_reported treated as non-validating (kept but visible).
- [ ] Backward-compat plan for existing `record-event` callers.
- [ ] PR #34 merged (label/order) to reduce confusion while redesign lands.
- [ ] Cron workflow installed in Aura for periodic refresh.

## 5. Recommended implementation slices

1. **S1 (now):** enforce evidence on promotion + reconcile flags + GitHub-closed+PASS => Done in sync + UI "awaiting closure" (partly done). Backfill PASS-without-evidence to flagged state.
2. **S2:** admission API/CLI + stop implicit touched admission; observed queue.
3. **S3:** split axes in schema + derived board column + UI badges/filters.
4. **S4:** VQ executed-PASS bridge + unified validation view.
5. **S5:** backfill/migration + retire old markdown tracking.

---
*Review note: this design is grounded in code review of `app/sprint.py`, `app/vq.py`, `app/db.py`, `app/rest.py`, `app/repo_identity.py`, `client/src/SprintLedger.tsx`, `client/src/ValidationQueue.tsx`, `partyline-client/covasant_partyline/{sprint,vq,cli}.py`, and live Sprint 18 data (90 1a items pre-grooming, 80 post-grooming; 34 PASS-stuck; 20 PASS-no-evidence; 97 PASS-no-evidence across all stages; GitHub spot checks on #3115/#3640/#2571/#2912/#3619/#6596/#1202/#2571 children).*
