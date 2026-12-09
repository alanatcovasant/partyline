# ADR: Sprint tracking model — membership, separate state axes, GitHub sync contract

**Date:** 2026-12-09 · **Status:** Accepted · **Issue:** [#47](https://github.com/alanatcovasant/partyline/issues/47)

## Context

Sprint 18 exposed that the sprint ledger misrepresented reality:

- `validation_passed` set `latest_result=PASS` but only promoted to stage `2` when
  `payload.close=true` — 14 PASS+evidence items sat in "1a deployed" until manually
  promoted (fixed as a bug in [#62](https://github.com/alanatcovasant/partyline/issues/62);
  the remaining hole is the *ordering* dependency it documented).
- Stage `1a` held 90 items mixing "deployed, not validated", "validated, awaiting closure",
  and "PASS with no evidence" — one overloaded column answering three questions.
- GitHub and Partyline diverged (closed upstream, open here; assignees mismatched) with no
  ingestion until the refresh queue ([#44](https://github.com/alanatcovasant/partyline/issues/44)).
- UI stage labels contradicted backend semantics ([#29](https://github.com/alanatcovasant/partyline/issues/29)).

This ADR settles the model going forward. The principle: **stop overloading `stage` — it
is a derived projection of three independent axes**, and make the axes the stored truth.

## Decision

### 1. Three independent axes; `stage` is derived, never primary

| Axis | Values | Authority |
|---|---|---|
| **delivery** | `planned → in-progress → pr → merged → deployed(build, target)` | Partyline events + GitHub PR/state |
| **validation** | `not-run → queued → running → PASS → FAIL` | Partyline only — `validation_command`, `latest_result`, `latest_evidence_url`, `latest_build_stamp` |
| **closure** | `open → closed(reason)` | GitHub is authoritative for open/closed; `reason` is Partyline metadata |

`stage` remains the rendered projection (Sprint tab keeps working) but is *computed from
the axes*, never the source of truth. `2` (Closed-Validated) requires `validation=PASS`
with evidence AND `closure=closed`. Anything closed without deployed PASS evidence is `2b`
by definition — it cannot be asserted directly.

**Done** = `validation=PASS` (with `evidence_url` + `build_stamp`) ∧ `closure=closed`.
Anything else — including `PASS` without evidence — is not done.

### 2. Sprint membership is explicit and audited

An item enters a sprint board through exactly four `origin` values:

- `committed` — seeded at sprint planning (`sprint seed`, SprintAdmin, REST upsert)
- `spillover` — carried from a prior sprint's open items; `metadata.rolled_from` records
  `{sprint, origin, stage}` lineage
- `touched` — auto-admission by an operational event (`record_event`, claim, message
  mention). Touched items are *observed work*, not plan — they don't count against the
  committed denominator and are excluded from velocity-vs-plan.
- `added` — manual mid-sprint admission (scope change; the event carries `requested_by`)

Admission requires `repo` in `owner/name` form and `issue_number`. Bare repo names are
rejected at admission (they broke GitHub fetch in the first refresh drain — 68 items with
`aura-web`/`underwright` could not resolve). Aliasing across org moves/case is handled by
`lower(repo)` matching plus a repo-alias table when a move is recorded.

### 3. GitHub↔Partyline sync contract

- **GitHub authoritative:** issue existence, title, assignee, labels, open/closed, merged PRs.
- **Partyline authoritative:** sprint membership + origin, deploy build/target, validation
  result/evidence/validator, owner-agent claims, operational events.
- Sync is **signal-driven + periodic**: writes that touch an issue (claims, releases,
  sprint events, `owner/repo#N` mentions) enqueue into `sprint_refresh_queue`; a drainer
  pushes `SprintItemSnapshot`s to `POST /api/sprint/{n}/github-sync`.
- Snapshots are **forward-only** on the projection (`_STAGE_RANK`) and **fill-only** on
  fields: GH assignee fills `owner` only when unset — a Partyline claim always wins.
  Partyline evidence (`latest_result`, `latest_build_stamp`, `latest_evidence_url`) is
  never overwritten by GitHub data.
- **Reconcile report** is a first-class output of the sync path: for every board item it
  reports ledger-vs-GitHub drift (closed-upstream/open-here, owner mismatch, PASS without
  evidence). A board is not "green" while anomalies exist.

### 4. Evidence rules are enforced at write time

- `latest_result=PASS` requires `evidence_url` non-empty — a bare PASS is rejected (`409`),
  so "PASS, unknown truth" can no longer be recorded.
- `closed` without PASS evidence lands in `2b`, never `2`; promotion `2b → 2` happens when
  the missing PASS+evidence later arrives (fix for [#62](https://github.com/alanatcovasant/partyline/issues/62)).
- `deployed` events require `build_stamp` + `deploy_target`; the stamp is what ties
  validation evidence to a specific shipped build.
- Every axis change is an event row with `agent_id` + `occurred_at` — the ledger stays
  append-only and replayable.

### 5. Validation queue and sprint ledger are one pipeline

The validation queue is not a separate system: "needs validation" =
`delivery=deployed ∧ validation=not-run|FAIL`. The VQ view is that query; sprint items
carry validation state directly. `queue_stage` on vq_items maps onto the same projection
so the two UIs cannot disagree on labels.

### 6. Migration / backfill

- Existing `stage` values map onto axes: `2` ⇒ validation=PASS + closure=closed;
  `1a` ⇒ delivery=deployed + validation≠PASS; `2b` ⇒ closure=closed + no PASS evidence.
- A backfill pass derives `validation` from `latest_result` and `closure` from GitHub
  state on next sync; rows missing evidence stay `2b`/`1a` — no invented PASS.
- Sprint-18 rows are a historical record; the window model ([#67](https://github.com/alanatcovasant/partyline/issues/67))
  already closed it. New enforcement applies to sprints ≥ 19.

## Consequences

- **Illegal states become unrepresentable:** PASS-without-evidence and closed-without-PASS
  can't be stored as "done".
- **Drift is detected, not assumed away:** the reconcile report is the gate, backed by the
  `sprint_refresh_queue` signal drain + periodic sync.
- **Follow-up work** (implementation issues file out of this ADR): [#62](https://github.com/alanatcovasant/partyline/issues/62)
  (event-order promotion), `POST /sprint/{n}/reconcile` report endpoint, repo-alias table,
  admission-time `owner/repo` normalization, evidence-required enforcement on
  `validation_passed`.
- Non-goal: this ADR does not replace `stage` in the API — the projection stays for
  consumers; the axes become the stored truth beneath it.
