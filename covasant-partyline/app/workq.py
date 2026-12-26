"""Work queue (phase 2, slice 1): a read-through mirror of GitHub issues, ordered, with an atomic pull.

GitHub is the source of every issue and of its triage fields (docs/PROPOSAL_Unified_Work_Queue_2026-11-03.md,
section 0). This module stores only a MIRROR of what a sync reports, plus nothing about claims: a claim is a
live row in the existing `claims` table keyed `issue:owner/repo#N`, so there is exactly one claim authority.
A direct `claim-issue` therefore takes an item out of the queue with no extra step, and `next` takes its
claim through the same all-or-nothing `db.claim_targets`.

Until the Project fields exist, the labels already used in the fleet stand in for them: `P0`..`P3`
(priority band), `sp-N` or `effort:N` (story points, Fibonacci), `severity:S1`..`S4`, `cluster:<name>`.
An explicit P label outranks a band derived from severity.
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone

from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

WORK_TTL_SECONDS = int(os.getenv("PARTYLINE_WORK_CLAIM_TTL", "14400"))  # 4h, renewed by re-pulling
# A sprint-scoped pull also takes items at this band or better even when not on the board —
# a P0/P1 must not wait behind sprint bookkeeping. Override with PARTYLINE_QUEUE_HP_BAND.
HIGH_PRIORITY_BAND = int(os.getenv("PARTYLINE_QUEUE_HP_BAND", "1"))
FIB = (1, 2, 3, 5, 8, 13)
CLAIM_LABEL = "partyline:claimed"
TEST_PREFIX = "zz/"
# Labels that mean "not new task work": decision/discussion items, parents, parked or finished work, work already
# under way, and fixes awaiting validation (a later phase). Override with PARTYLINE_QUEUE_EXCLUDE_LABELS.
EXCLUDE_LABELS = frozenset(x.strip().lower() for x in os.getenv(
    "PARTYLINE_QUEUE_EXCLUDE_LABELS",
    "epic,spike,question,discussion,needs-decision,wontfix,duplicate,invalid,deferred,on-hold,blocked,use-case,"
    "in-progress,completed,pending-deploy,deployed").split(",") if x.strip())
CLOSE_GUARD_MIN = 5       # a complete sync that would close more than this many entries ...
_FAR = datetime(9999, 1, 1, tzinfo=timezone.utc)  # sorts rows with no timestamp last
CLUSTER_CAP_POINTS = 13  # a cluster is one branch and one PR, so it is capped at the top of the scale
CLOSE_GUARD_FRACTION = 0.2 # ... and more than this share of the repo's open entries is refused unless forced
STATES = ("ready", "untriaged", "claimed", "excluded", "external", "closed")
_REPO = r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"
_REF = r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[0-9]+$"
_SEV_BAND = {"S1": 0, "S2": 1, "S3": 2, "S4": 3}


def parse_labels(labels: list[str]) -> dict:
    """Triage fields carried by labels. Pure, so the rules are tested without a database."""
    priority = severity = cluster = None
    points: list[int] = []
    for raw in labels:
        name = raw.strip()
        if m := re.fullmatch(r"[Pp]([0-3])", name):
            priority = min(int(m.group(1)), priority if priority is not None else 9)
        elif m := re.fullmatch(r"(?i)severity:\s*s([1-4])", name):
            severity = f"S{m.group(1)}" if severity is None else min(severity, f"S{m.group(1)}")
        elif m := re.fullmatch(r"(?i)(?:sp-|effort:\s*)(\d+)", name):
            if int(m.group(1)) in FIB:
                points.append(int(m.group(1)))
        elif m := re.fullmatch(r"(?i)cluster:\s*(\S.*)", name):
            cluster = cluster or m.group(1).strip().lower()
    band = priority if priority is not None else _SEV_BAND.get(severity)
    return {"priority": f"P{priority}" if priority is not None else None, "severity": severity,
            "points": max(points) if points else None, "cluster": cluster, "band": band,
            "claim_label": CLAIM_LABEL in labels}


def excluded_by(labels: list[str]) -> str | None:
    return next((x for x in (n.strip() for n in labels) if x.lower() in EXCLUDE_LABELS), None)


class Issue(BaseModel):
    number: int = Field(ge=1)
    title: str = Field(max_length=1000)
    url: str | None = Field(None, max_length=500)
    state: str = Field("open", pattern=r"^(?i:open|closed)$")
    labels: list[str] = Field(default_factory=list, max_length=100)
    assignees: list[str] = Field(default_factory=list, max_length=50)
    created_at: datetime | None = None
    updated_at: datetime | None = None


class Sync(BaseModel):
    agent_id: str = Field(min_length=1, max_length=200)
    repo: str = Field(pattern=_REPO, max_length=200)
    viewer: str | None = Field(None, min_length=1, max_length=100)  # the OPERATOR login: an assignee equal to it
    issues: list[Issue] = Field(max_length=2000)                       # is ordinary work, not a claim
    complete: bool = False  # True = `issues` is EVERY open issue, so an open entry not listed was closed
    change_operator: bool = False  # accept a different operator than the one this repo was last synced with
    force_close: bool = False      # apply a closure the guard would refuse as implausibly large


class Next(BaseModel):
    agent_id: str = Field(min_length=1, max_length=200)
    queue: str | None = Field(None, max_length=200)  # a repo ("Aura" or "covasant/Aura"); default: the agent's own
    branch: str | None = Field(None, max_length=200)
    sprint: int | None = Field(None, ge=0)  # layered pull: board, then other live sprints, then band <= HIGH_PRIORITY_BAND; 0 = current


class Release(BaseModel):
    agent_id: str = Field(min_length=1, max_length=200)
    issue_ref: str = Field(pattern=_REF, max_length=300)
    # a verified "closed upstream" verdict (#86): the reporter just looked at GitHub, so the mirror is
    # corrected in the same call and the item cannot drift back into `ready`. Never accepts "open".
    gh_state: str | None = Field(None, pattern=r"^(?i:closed)$")
    keep_status: bool = False  # do not auto-transition the agent work status to available


# claimed = a live row in `claims` for this issue; compared case-insensitively because repo casing varies
_SELECT_COLS = """
SELECT w.source_ref, w.repo, w.number, w.title, w.url, w.gh_state, w.priority, w.severity, w.points, w.cluster,
       w.band, w.claim_label, w.external_claim, w.excluded_by, w.operator, w.gh_created_at, w.gh_updated_at, w.first_seen_at, w.synced_at,
       c.agent_id AS claimed_by, c.expires_at AS claimed_until,
       CASE WHEN w.gh_state <> 'open' THEN 'closed'
            WHEN c.agent_id IS NOT NULL THEN 'claimed'
            WHEN w.excluded_by IS NOT NULL THEN 'excluded'
            WHEN w.external_claim IS NOT NULL THEN 'external'
            WHEN w.band IS NULL OR w.points IS NULL THEN 'untriaged'
            ELSE 'ready' END AS state"""
_SELECT_FROM = """
  FROM work_items w
  LEFT JOIN claims c ON lower(c.resource_path) = lower('issue:' || w.source_ref) AND c.expires_at > now()
"""
_SELECT = _SELECT_COLS + _SELECT_FROM
_ORDER = " ORDER BY w.band NULLS LAST, w.points NULLS LAST, w.gh_created_at NULLS LAST, w.source_ref"


def _registered(conn, agent_id: str) -> dict:
    from . import db

    row = conn.execute("SELECT agent_id, repo FROM agents WHERE agent_id = %s", (agent_id,)).fetchone()
    if not row:
        raise ValueError("agent is not registered; register before using the work queue")
    db._heartbeat(conn, agent_id)
    return row


def sync(body: Sync) -> dict:
    from . import db
    from psycopg.types.json import Jsonb

    if not body.viewer:
        raise ValueError("the operator login is unknown; pass --operator (or set PARTYLINE_OPERATOR)")
    added = updated = closed = 0
    seen = []
    skipped = None
    with db.get_pool().connection() as conn:
        _registered(conn, body.agent_id)
        # One operator per repo: external claims are "assigned to anyone but the operator", so a sync made under
        # another login would re-label every issue assigned to the operator and flip them on each sync.
        prev = conn.execute("SELECT operator FROM work_items WHERE repo=%s AND operator IS NOT NULL "
                            "ORDER BY synced_at DESC LIMIT 1", (body.repo,)).fetchone()
        if prev and prev["operator"] != body.viewer and not body.change_operator:
            raise ValueError(f"{body.repo} is mirrored with operator {prev['operator']}, but this sync used "
                             f"{body.viewer}; pass --operator {prev['operator']}, or --change-operator to switch")
        for it in body.issues:
            ref = f"{body.repo}#{it.number}"
            seen.append(ref)
            f = parse_labels(it.labels)
            others = [a for a in it.assignees if a and a != body.viewer]
            row = conn.execute(
                """INSERT INTO work_items (source_ref, repo, number, title, url, gh_state, labels, assignees,
                          priority, severity, points, cluster, band, claim_label, external_claim, operator,
                          excluded_by, gh_created_at, gh_updated_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (source_ref) DO UPDATE SET
                     title=EXCLUDED.title, url=EXCLUDED.url, gh_state=EXCLUDED.gh_state, labels=EXCLUDED.labels,
                     assignees=EXCLUDED.assignees, priority=EXCLUDED.priority, severity=EXCLUDED.severity,
                     points=EXCLUDED.points, cluster=EXCLUDED.cluster, band=EXCLUDED.band,
                     claim_label=EXCLUDED.claim_label, external_claim=EXCLUDED.external_claim,
                     operator=EXCLUDED.operator, excluded_by=EXCLUDED.excluded_by,
                     gh_created_at=EXCLUDED.gh_created_at, gh_updated_at=EXCLUDED.gh_updated_at, synced_at=now()
                   RETURNING (xmax = 0) AS inserted""",
                (ref, body.repo, it.number, it.title, it.url, it.state.lower(), Jsonb(it.labels), Jsonb(it.assignees),
                 f["priority"], f["severity"], f["points"], f["cluster"], f["band"], f["claim_label"],
                 others[0] if others else None, body.viewer, excluded_by(it.labels),
                 it.created_at, it.updated_at)).fetchone()
            added += bool(row["inserted"])
            updated += not row["inserted"]
        if body.complete:
            # A login that can see fewer issues than the operator (token scope, a private area) looks exactly
            # like "everything else was closed", so an implausibly large closure is held back unless forced.
            vanished = conn.execute("SELECT count(*) AS n FROM work_items WHERE repo=%s AND gh_state='open' "
                                    "AND NOT (source_ref = ANY(%s))", (body.repo, seen)).fetchone()["n"]
            open_now = conn.execute("SELECT count(*) AS n FROM work_items WHERE repo=%s AND gh_state='open'",
                                    (body.repo,)).fetchone()["n"]
            if vanished > CLOSE_GUARD_MIN and vanished > CLOSE_GUARD_FRACTION * open_now and not body.force_close:
                skipped = (f"{vanished} of {open_now} open entries are missing from this sync, which looks like a "
                           "partial view rather than closures; none were closed (pass --confirm-close to apply)")
            else:
                closed = conn.execute(
                    "UPDATE work_items SET gh_state='closed', synced_at=now() "
                    "WHERE repo=%s AND gh_state='open' AND NOT (source_ref = ANY(%s))", (body.repo, seen)).rowcount
        elif body.force_close:
            skipped = ("--confirm-close has no effect on a partial sync: closures are only inferred "
                       "from the complete open-issue list (drop --partial, or sync the closed issues "
                       "themselves — the CLI piggybacks recently-closed issues on every sync)")
        conn.commit()
    return {"repo": body.repo, "operator": body.viewer, "received": len(body.issues), "added": added,
            "updated": updated, "closed_upstream": closed, "complete": body.complete, "closure_skipped": skipped}


def _scope_sql(queue: str | None, agent_repo: str) -> tuple[str, list]:
    scope = (queue or agent_repo).strip().lower()
    if "/" in scope:
        return " AND lower(w.repo) = %s", [scope]
    return " AND lower(split_part(w.repo, '/', 2)) = %s", [scope]


def _key(r):
    """The Python twin of `_ORDER`, NULLS LAST included: a seat can directly claim an untriaged issue, so a
    resumed unit may hold rows with no band or points, and None does not compare with an int."""
    return (r["band"] is None, r["band"] or 0, r["points"] is None, r["points"] or 0,
            r["gh_created_at"] or _FAR, r["source_ref"])


def form_clusters(ready: list[dict]) -> list[list[dict]]:
    """Group ready issues into the units `work next` hands out. Issues sharing a `cluster:` label in one repo
    travel together; an unlabelled issue is a cluster of one. A cluster's priority is its best member's, and
    its points are capped at CLUSTER_CAP_POINTS (the overflow stays ready and forms the next unit)."""
    groups: dict = {}
    for r in ready:
        groups.setdefault((r["repo"].lower(), r["cluster"]) if r["cluster"] else ("single", r["source_ref"]), []).append(r)
    units = []
    for members in groups.values():
        members.sort(key=_key)
        unit, total = [], 0
        for m in members:
            if unit and total + m["points"] > CLUSTER_CAP_POINTS:
                units.append(unit)
                unit, total = [], 0
            unit.append(m)
            total += m["points"]
        units.append(unit)
    # cluster layer = best member's pull_tier (sprint-scoped pulls only; unscoped rows carry none);
    # then band, then the cheaper unit first, as single issues are ordered
    units.sort(key=lambda u: (min(m.get("pull_tier", 0) for m in u),
                              u[0]["band"], sum(m["points"] for m in u), _key(u[0])))
    return units


def _unit(members: list[dict], resumed: bool, conn) -> dict:
    refs = [m["source_ref"] for m in members]
    rows = conn.execute(_SELECT + " WHERE w.source_ref = ANY(%s)", (refs,)).fetchall()
    rows.sort(key=_key)
    lead = rows[0]
    return {**lead, "resumed": resumed,
            "cluster_priority": min((r["band"] for r in rows if r["band"] is not None), default=None), "cluster_points": sum(r["points"] or 0 for r in rows),
            "members": [{k: r[k] for k in ("source_ref", "title", "url", "band", "points", "state")} for r in rows]}


def _journal_next(body: Next, result: str, sprint_no: int | None, unit: dict | None = None,
                  detail: str | None = None) -> None:
    """Every pull — hit or miss — lands in the domain event journal (`partyline events`, /api/events)."""
    from . import events

    attrs = {"agent_id": body.agent_id, "actor_agent_id": body.agent_id, "queue": body.queue,
             "branch": body.branch, "sprint": sprint_no, "result": result}
    if detail:
        attrs["detail"] = detail
    if unit:
        attrs["members"] = [m["source_ref"] for m in unit["members"]]
        attrs["band"] = unit.get("cluster_priority")
        if unit.get("pull_tier") is not None:
            attrs["pull_tier"] = unit["pull_tier"]
        attrs["points"] = unit.get("cluster_points")
        attrs["resumed"] = unit["resumed"]
    events.emit_internal("work.next", source="partyline.workq",
                         repo=unit["repo"] if unit else None,
                         target=("issue:" + unit["source_ref"].lower()) if unit else None,
                         attributes=attrs)


def _record_sprint_claims(agent_id: str, sprint_no: int | None, unit: dict) -> None:
    """Journal a fresh pull on the sprint ledger: a `claimed` event per member against `sprint_no` (or the
    current sprint when the pull was not sprint-scoped), which also gives each member a board owner and
    auto-enrolls unplanned work as `touched` — the design's mechanism for tracking unplanned pickups."""
    from . import sprint as sprint_mod

    if sprint_no is None:
        cur = sprint_mod.get_current_sprint()
        sprint_no = cur["sprint_number"] if cur else None
    if sprint_no is None:
        return
    for m in unit["members"]:
        repo, _, num = m["source_ref"].rpartition("#")
        try:
            sprint_mod.record_event(sprint_no, sprint_mod.SprintEventCreate(
                issue_number=int(num), repo=repo, event_type="claimed", agent_id=agent_id,
                payload={"title": m["title"], "points": m["points"], "band": m["band"], "via": "work next"}))
        except Exception as exc:
            log.warning("sprint claim event failed sprint=%s ref=%s: %s", sprint_no, m["source_ref"], exc)


def next_item(body: Next) -> dict:
    """Resume this seat's own claimed unit, else claim the best ready cluster in scope (all members, or none).
    `sprint` scopes the pull in three draining layers — this sprint's board, then other live
    sprints (the backlog / next sprint), then high-priority items anywhere in scope
    (`0` resolves the current sprint)."""
    from . import db
    from . import sprint as sprint_mod

    cur = sprint_mod.get_current_sprint()
    active_sprint = cur["sprint_number"] if cur else None
    sprint_no = body.sprint
    if sprint_no == 0:
        if cur is None:
            raise LookupError("no active sprint to scope the pull to; pull unscoped instead (work next --all)")
        sprint_no = active_sprint
    # Sprint scope is two LEFT joins forming three pull layers (Alan, 2026-12-18):
    #   0. enrolled on this sprint's board
    #   1. enrolled on any other live sprint (status <> 'completed') — the backlog / next sprint
    #   2. high-priority work anywhere in scope (band <= HIGH_PRIORITY_BAND)
    # Layers drain strictly in order; band -> points -> oldest orders inside each layer.
    cols_sql, join_sql, join_args, sprint_eligible_sql, sprint_eligible_args = _SELECT_COLS, "", [], "", []
    if sprint_no is not None:
        cols_sql += (", CASE WHEN si.issue_number IS NOT NULL THEN 0"
                     "      WHEN os.issue_number IS NOT NULL THEN 1 ELSE 2 END AS pull_tier")
        join_sql = (" LEFT JOIN sprint_items si ON si.sprint_number = %s AND lower(si.repo) = lower(w.repo)"
                    " AND si.issue_number = w.number"
                    " LEFT JOIN (SELECT DISTINCT lower(si2.repo) AS repo, si2.issue_number"
                    "            FROM sprint_items si2"
                    "            JOIN sprints s2 ON s2.sprint_number = si2.sprint_number"
                    "            WHERE si2.sprint_number <> %s AND s2.status <> 'completed')"
                    "        os ON os.repo = lower(w.repo) AND os.issue_number = w.number")
        join_args = [sprint_no, sprint_no]
        sprint_eligible_sql = (" AND (si.issue_number IS NOT NULL OR os.issue_number IS NOT NULL"
                               " OR w.band <= %s)")
        sprint_eligible_args = [HIGH_PRIORITY_BAND]
    # #98 (Alan, 2026-12-16): `use-case` keeps excluding globally EXCEPT for items on the ACTIVE sprint
    # board that are fully triaged (band+points+cluster) and carry none of needs-spec/pending-deploy/deployed.
    # excluded_by is first-match, so the disqualifiers are checked on the labels array — a row whose
    # excluded_by is 'use-case' can still carry pending-deploy.
    uc_sql, uc_args = "", []
    if active_sprint is not None:
        uc_sql = (" OR (w.excluded_by = 'use-case' AND w.cluster IS NOT NULL"
                  " AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements_text(w.labels) lbl"
                  "                WHERE lower(lbl) IN ('needs-spec','pending-deploy','deployed'))"
                  " AND EXISTS (SELECT 1 FROM sprint_items si2 WHERE si2.sprint_number = %s"
                  "             AND lower(si2.repo) = lower(w.repo) AND si2.issue_number = w.number))")
        uc_args = [active_sprint]

    with db.get_pool().connection() as conn:
        agent = _registered(conn, body.agent_id)
        own = conn.execute(
            _SELECT + " WHERE w.gh_state='open' AND c.agent_id = %s" + _ORDER, (body.agent_id,)).fetchall()
        if own:
            out = _unit(own, True, conn)
            db._set_agent_work_status_conn(
                conn, body.agent_id, "busy", "work next", out["source_ref"])
            conn.commit()
            _journal_next(body, "resumed", sprint_no, out)
            return out
        scope_sql, scope_args = _scope_sql(body.queue, agent["repo"])
        ready = conn.execute(
            cols_sql + _SELECT_FROM + join_sql +
            " WHERE w.gh_state='open' AND c.agent_id IS NULL AND w.external_claim IS NULL"
            " AND (w.excluded_by IS NULL" + uc_sql + ")"
            " AND w.band IS NOT NULL AND w.points IS NOT NULL" + sprint_eligible_sql + scope_sql,
            join_args + uc_args + sprint_eligible_args + scope_args).fetchall()
        conn.commit()
    for unit in form_clusters(ready)[:25]:
        ok, _rows, _blocker = db.claim_targets(
            body.agent_id, unit[0]["repo"], body.branch,
            [("issue:" + m["source_ref"].lower(), "issue") for m in unit],
            "exclusive", "work next", WORK_TTL_SECONDS)
        if ok:
            with db.get_pool().connection() as conn:
                out = _unit(unit, False, conn)
            if sprint_no is not None:
                out["pull_tier"] = min(m.get("pull_tier", 0) for m in unit)
            _record_sprint_claims(body.agent_id, sprint_no, out)
            _journal_next(body, "claimed", sprint_no, out)
            return out
    detail = "all ready units are held by others" if ready else "nothing ready in this queue"
    _journal_next(body, "empty", sprint_no, None, detail)
    raise LookupError(detail)


def release(body: Release) -> dict:
    from . import db, events

    with db.get_pool().connection() as conn:
        _registered(conn, body.agent_id)
        rows = conn.execute(
            "DELETE FROM claims WHERE lower(resource_path) = lower(%s) AND agent_id = %s RETURNING repo, resource_path",
            ("issue:" + body.issue_ref, body.agent_id),
        ).fetchall()
        # The verdict is honoured even when the seat held no claim (a stale row spotted in `queue list`
        # is closed the same way): a closed row is strictly better information than a stale-open one.
        closed = 0
        if body.gh_state:
            closed = conn.execute("UPDATE work_items SET gh_state='closed', synced_at=now() "
                                  "WHERE lower(source_ref) = lower(%s)", (body.issue_ref,)).rowcount
        if rows and not body.keep_status:
            db._auto_available_if_idle_conn(conn, body.agent_id)
        conn.commit()
    for row in rows:
        events.emit_internal(
            "claim.released",
            source="partyline.workq",
            repo=row["repo"],
            target=row["resource_path"],
            attributes={
                "resource_path": row["resource_path"],
                "released_by": body.agent_id,
                "actor_agent_id": body.agent_id,
            },
        )
    return {"issue_ref": body.issue_ref, "released": bool(rows), "closed_upstream": closed}


def list_items(repo: str | None = None, state: str | None = None, limit: int = 200) -> list[dict]:
    from . import db

    if state and state not in STATES:
        raise ValueError("state must be one of " + ", ".join(STATES))
    args: list = []
    where = ""
    if repo:
        where = " WHERE " + ("lower(w.repo) = %s" if "/" in repo else "lower(split_part(w.repo, '/', 2)) = %s")
        args.append(repo.strip().lower())
    sql = f"SELECT * FROM ({_SELECT}{where}) q" + (" WHERE state = %s" if state else "")
    if state:
        args.append(state)
    args.append(max(1, min(limit, 1000)))
    order = " ORDER BY band NULLS LAST, points NULLS LAST, gh_created_at NULLS LAST, source_ref LIMIT %s"
    with db.get_pool().connection() as conn:
        return conn.execute(sql + order, args).fetchall()


def audit(repo: str | None = None) -> dict:
    """What the queue cannot vouch for: untriaged intake, external claims, labels with no live claim, and
    work closed upstream while a seat still holds it. `last_sync` says how fresh the mirror is."""
    rows = list_items(repo, None, 1000)
    open_rows = [r for r in rows if r["state"] != "closed"]

    def brief(r):
        return {k: r[k] for k in ("source_ref", "title", "state", "claimed_by", "external_claim", "gh_created_at")}

    from . import db

    with db.get_pool().connection() as conn:
        syncs = conn.execute("SELECT repo, max(synced_at) AS last_sync, count(*) FILTER (WHERE gh_state='open') AS open "
                             "FROM work_items GROUP BY repo ORDER BY repo").fetchall()
        closed_held = conn.execute(
            _SELECT + " WHERE w.gh_state='closed' AND c.agent_id IS NOT NULL").fetchall()
    return {
        "counts": {s: sum(1 for r in rows if r["state"] == s) for s in STATES},
        "untriaged": [brief(r) for r in sorted(open_rows, key=lambda r: r["gh_created_at"] or _FAR)
                      if r["state"] == "untriaged"],
        "external_claims": [brief(r) for r in open_rows if r["state"] == "external"],
        "excluded": [{**brief(r), "excluded_by": r["excluded_by"]} for r in open_rows if r["state"] == "excluded"],
        "label_without_live_claim": [brief(r) for r in open_rows if r["claim_label"] and not r["claimed_by"]],
        "closed_upstream_while_claimed": [brief(r) for r in closed_held],
        "last_sync": syncs,
    }


def purge_test_repo(repo: str) -> dict:
    """Delete mirror rows of a reserved test repo (`zz/...`); real repos' rows are never purged here.
    Sprint-board rows a test repo materialized (enrollment events, board items) go too — a `zz/` issue
    must not linger on a real sprint's board after a validation run."""
    from . import db

    if not repo.strip().lower().startswith(TEST_PREFIX):
        raise ValueError(f"only test repos starting with '{TEST_PREFIX}' can be purged")
    with db.get_pool().connection() as conn:
        n = conn.execute("DELETE FROM work_items WHERE lower(repo) = %s", (repo.strip().lower(),)).rowcount
        conn.execute("DELETE FROM claims WHERE lower(resource_path) LIKE %s", (f"issue:{repo.strip().lower()}#%",))
        si = conn.execute("DELETE FROM sprint_items WHERE lower(repo) = %s", (repo.strip().lower(),)).rowcount
        se = conn.execute("DELETE FROM sprint_events WHERE lower(repo) = %s", (repo.strip().lower(),)).rowcount
        conn.commit()
        return {"repo": repo, "deleted_items": n, "deleted_sprint_items": si, "deleted_sprint_events": se}
