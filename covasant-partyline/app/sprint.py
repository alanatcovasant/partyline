"""Sprint operational tracking: sprints, append-only events, live materialized state,
and markdown snapshot rendering.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field

from . import db
from .repo_identity import canonical_repo

log = logging.getLogger("partyline.sprint")

STAGES = ("1a", "1b", "1c", "1d", "1e", "2", "2b")
ORIGINS = ("committed", "spillover", "touched")


class SprintGoal(BaseModel):
    """A typed goal linked to a sprint."""
    id: str | None = None
    title: str = Field(min_length=1, max_length=500)
    description: str | None = Field(None, max_length=2000)
    owner: str | None = Field(None, max_length=200)
    status: str = Field("planned", max_length=32)
    linked_issues: list[int] = Field(default_factory=list)


class SprintCreate(BaseModel):
    sprint_number: int = Field(ge=1)
    title: str = Field(min_length=1, max_length=500)
    theme: str | None = Field(None, max_length=500)
    start_date: str | None = None
    end_date: str | None = None
    status: str = Field("active", max_length=32)
    capacity_days: float | None = None
    goals: list[SprintGoal | dict[str, Any]] = Field(default_factory=list)
    target_points: int | None = None
    default_repo: str | None = Field(None, max_length=200)
    repos: list[str] = Field(default_factory=list)
    milestones: list[dict[str, Any]] = Field(default_factory=list)
    release_builds: list[str] = Field(default_factory=list)
    retro: dict[str, Any] | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class SprintEventCreate(BaseModel):
    issue_number: int = Field(ge=1)
    repo: str = Field(min_length=1, max_length=200)
    event_type: str = Field(min_length=1, max_length=64)
    agent_id: str | None = Field(None, max_length=200)
    seat_id: str | None = Field(None, max_length=200)
    pr_number: int | None = None
    commit_sha: str | None = Field(None, max_length=64)
    deploy_target: str | None = Field(None, max_length=128)
    build_stamp: str | None = Field(None, max_length=128)
    validation_command: str | None = Field(None, max_length=1000)
    result: str | None = Field(None, max_length=32)
    evidence_url: str | None = Field(None, max_length=2000)
    idempotency_key: str | None = Field(None, max_length=256)
    payload: dict[str, Any] = Field(default_factory=dict)
    occurred_at: str | None = None


class SprintItemSeed(BaseModel):
    issue_number: int = Field(ge=1)
    repo: str = Field(min_length=1, max_length=200)
    title: str | None = None
    origin: str = Field("touched", max_length=32)
    stage: str = Field("1d", max_length=16)
    points: int = 0
    owner: str | None = None
    validator_script: str | None = None
    latest_result: str | None = None
    latest_build_stamp: str | None = None
    latest_evidence_url: str | None = None
    prs: list[int] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SprintItemSnapshot(BaseModel):
    """A GitHub-observed state for one issue, pushed by `sprint refresh` (#44)."""
    repo: str = Field(min_length=1, max_length=200)
    issue_number: int = Field(ge=1)
    gh_state: str | None = Field(None, max_length=16)  # open | closed
    assignees: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    merged_prs: list[int] = Field(default_factory=list)
    points: int | None = None


class SprintGitHubSyncFailed(BaseModel):
    repo: str
    issue_number: int
    error: str = "fetch failed"


class SprintGitHubSync(BaseModel):
    items: list[SprintItemSnapshot] = Field(default_factory=list)
    # Fetch failures reported by the drainer (#51/#78): tracked per ref; refs that
    # can't ever resolve (no owner/repo form) or fail 3x are marked state='dead'
    # so they stop poisoning every drain.
    failed: list[SprintGitHubSyncFailed] = Field(default_factory=list)


class SprintSeedBatch(BaseModel):
    sprint_number: int = Field(ge=1)
    title: str | None = None
    theme: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    capacity_days: float | None = None
    goals: list[SprintGoal | dict[str, Any]] = Field(default_factory=list)
    items: list[SprintItemSeed] = Field(default_factory=list)


def create_or_update_sprint(body: SprintCreate) -> dict[str, Any]:
    with db.get_pool().connection() as conn:
        row = conn.execute(
            """INSERT INTO sprints (sprint_number, title, theme, start_date, end_date, status, capacity_days, goals,
                   target_points, default_repo, repos, milestones, release_builds, retro, metadata, updated_at)
               VALUES (%s, %s, %s, %s::timestamptz, %s::timestamptz, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
               ON CONFLICT (sprint_number) DO UPDATE
               SET title = EXCLUDED.title,
                   theme = COALESCE(EXCLUDED.theme, sprints.theme),
                   start_date = COALESCE(EXCLUDED.start_date, sprints.start_date),
                   end_date = COALESCE(EXCLUDED.end_date, sprints.end_date),
                   status = EXCLUDED.status,
                   capacity_days = COALESCE(EXCLUDED.capacity_days, sprints.capacity_days),
                   goals = CASE WHEN EXCLUDED.goals <> '[]'::jsonb THEN EXCLUDED.goals ELSE sprints.goals END,
                   target_points = COALESCE(EXCLUDED.target_points, sprints.target_points),
                   default_repo = COALESCE(EXCLUDED.default_repo, sprints.default_repo),
                   repos = CASE WHEN EXCLUDED.repos <> '[]'::jsonb THEN EXCLUDED.repos ELSE sprints.repos END,
                   milestones = CASE WHEN EXCLUDED.milestones <> '[]'::jsonb THEN EXCLUDED.milestones ELSE sprints.milestones END,
                   release_builds = CASE WHEN EXCLUDED.release_builds <> '[]'::jsonb THEN EXCLUDED.release_builds ELSE sprints.release_builds END,
                   retro = COALESCE(EXCLUDED.retro, sprints.retro),
                   metadata = sprints.metadata || EXCLUDED.metadata,
                   updated_at = now()
               RETURNING *""",
            (
                body.sprint_number,
                body.title,
                body.theme,
                body.start_date,
                body.end_date,
                body.status,
                body.capacity_days,
                json.dumps([g.model_dump() if hasattr(g, "model_dump") else g for g in body.goals]),
                body.target_points,
                body.default_repo,
                json.dumps(body.repos),
                json.dumps(body.milestones),
                json.dumps(body.release_builds),
                json.dumps(body.retro) if body.retro is not None else None,
                json.dumps(body.metadata),
            ),
        ).fetchone()
        row = dict(row)
        n = body.sprint_number
        if row["status"] == "active":
            # Exactly one active sprint at a time: activating N completes the others.
            completed = conn.execute(
                "UPDATE sprints SET status = 'completed', updated_at = now() "
                "WHERE status = 'active' AND sprint_number <> %s RETURNING sprint_number",
                (n,),
            ).fetchall()
            if completed:
                log.info("sprint %s activated; auto-completed %s", n, [r["sprint_number"] for r in completed])
            # Activation opens the window: chain to the previous sprint's end, or now.
            if row["start_date"] is None:
                prev = _adjacent_sprint(conn, n, "prev")
                start = prev["end_date"] if prev and prev["end_date"] else datetime.now(timezone.utc)
                row = dict(conn.execute(
                    "UPDATE sprints SET start_date = %s, updated_at = now() "
                    "WHERE sprint_number = %s RETURNING *",
                    (start, n),
                ).fetchone())
        _enforce_window(conn, row)
        conn.commit()
    return row


def _adjacent_sprint(conn, sprint_number: int, direction: str) -> dict[str, Any] | None:
    if direction == "prev":
        row = conn.execute(
            "SELECT sprint_number, start_date, end_date FROM sprints "
            "WHERE sprint_number < %s ORDER BY sprint_number DESC LIMIT 1",
            (sprint_number,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT sprint_number, start_date, end_date FROM sprints "
            "WHERE sprint_number > %s ORDER BY sprint_number LIMIT 1",
            (sprint_number,),
        ).fetchone()
    return dict(row) if row else None


def _enforce_window(conn, row: dict[str, Any]) -> None:
    """Enforce the contiguous [start, end) window invariant on a sprint row.

    A sprint's start must equal the previous sprint's end (backfilled when the
    previous end is unset) and its end must equal the next sprint's start, so
    windows tile time without overlap or gaps. Non-contiguous writes are refused.
    """
    n = row["sprint_number"]
    start, end = row["start_date"], row["end_date"]
    if start is not None and end is not None and end <= start:
        raise ValueError(f"sprint {n}: end_date {end} must be after start_date {start}")
    if start is not None:
        prev = _adjacent_sprint(conn, n, "prev")
        if prev is not None:
            if prev["end_date"] is None:
                conn.execute(
                    "UPDATE sprints SET end_date = %s, updated_at = now() WHERE sprint_number = %s",
                    (start, prev["sprint_number"]),
                )
                log.info("sprint %s: backfilled sprint %s end_date = %s (contiguity)", n, prev["sprint_number"], start)
            elif prev["end_date"] != start:
                raise ValueError(
                    f"sprint {n}: start_date {start} is not contiguous with sprint "
                    f"{prev['sprint_number']} end_date {prev['end_date']} — windows must tile without overlap or gaps"
                )
    if end is not None:
        nxt = _adjacent_sprint(conn, n, "next")
        if nxt is not None and nxt["start_date"] is not None and nxt["start_date"] != end:
            raise ValueError(
                f"sprint {n}: end_date {end} is not contiguous with sprint "
                f"{nxt['sprint_number']} start_date {nxt['start_date']} — windows must tile without overlap or gaps"
            )


def get_sprint(sprint_number: int) -> dict[str, Any] | None:
    with db.get_pool().connection() as conn:
        row = conn.execute(
            "SELECT * FROM sprints WHERE sprint_number = %s",
            (sprint_number,),
        ).fetchone()
        return dict(row) if row else None


def list_all_sprints() -> list[dict[str, Any]]:
    """All sprints + per-sprint board rollups in one query — powers the sprint
    navigator (status, window, items, delivered/open points, goal count)."""
    with db.get_pool().connection() as conn:
        rows = conn.execute(
            """SELECT s.*,
                      COALESCE(a.item_count, 0) AS item_count,
                      COALESCE(a.open_points, 0) AS open_points,
                      COALESCE(a.closed_points, 0) AS closed_points,
                      COALESCE(a.total_points, 0) AS total_points,
                      COALESCE(a.open_items, 0) AS open_items,
                      COALESCE(a.closed_items, 0) AS closed_items
                 FROM sprints s
                 LEFT JOIN (
                     SELECT sprint_number,
                            count(*) AS item_count,
                            sum(points) FILTER (WHERE stage NOT IN ('2','2b')) AS open_points,
                            sum(points) FILTER (WHERE stage IN ('2','2b')) AS closed_points,
                            sum(points) AS total_points,
                            count(*) FILTER (WHERE stage NOT IN ('2','2b')) AS open_items,
                            count(*) FILTER (WHERE stage IN ('2','2b')) AS closed_items
                       FROM sprint_items
                      GROUP BY sprint_number
                 ) a ON a.sprint_number = s.sprint_number
                ORDER BY s.sprint_number DESC"""
        ).fetchall()
        return [dict(r) for r in rows]


def get_sprint_with_items(sprint_number: int) -> dict[str, Any] | None:
    """Return sprint metadata + summary + items in one call."""
    sp = get_sprint(sprint_number)
    if not sp:
        return None
    summary = get_summary(sprint_number)
    items = list_items(sprint_number, limit=5000)
    return {
        "sprint": sp,
        "summary": summary,
        "items": items,
    }


def get_current_sprint() -> dict[str, Any] | None:
    """The sprint whose [start_date, end_date) window contains now().

    Falls back to the highest-numbered active sprint (covers unbounded windows),
    then the highest-numbered sprint overall; logs when a fallback is used.
    """
    with db.get_pool().connection() as conn:
        row = conn.execute(
            """SELECT * FROM sprints
                WHERE status = 'active' AND start_date IS NOT NULL
                  AND start_date <= now() AND (end_date IS NULL OR end_date > now())
                ORDER BY sprint_number DESC LIMIT 1"""
        ).fetchone()
        if row:
            return dict(row)
        row = conn.execute(
            "SELECT * FROM sprints WHERE status = 'active' ORDER BY sprint_number DESC LIMIT 1"
        ).fetchone()
        if row:
            log.info(
                "get_current_sprint: no active window contains now(); "
                "falling back to highest active sprint %s", row["sprint_number"],
            )
            return dict(row)
        row = conn.execute(
            "SELECT * FROM sprints ORDER BY sprint_number DESC LIMIT 1"
        ).fetchone()
        if row:
            log.info(
                "get_current_sprint: no active sprint; "
                "falling back to highest-numbered sprint %s", row["sprint_number"],
            )
            return dict(row)
        return None


def list_sprints() -> list[dict[str, Any]]:
    with db.get_pool().connection() as conn:
        rows = conn.execute(
            "SELECT * FROM sprints ORDER BY sprint_number DESC"
        ).fetchall()
        return [dict(r) for r in rows]


def record_event(sprint_number: int, event: SprintEventCreate) -> dict[str, Any]:
    # Repo is part of the sprint_items identity key. Fold org moves and case spelling at
    # the write boundary so one GitHub issue can never materialize as two board rows.
    event = event.model_copy(update={"repo": canonical_repo(event.repo)})
    with db.get_pool().connection() as conn:
        # Check sprint existence or auto-create basic sprint record
        sprint = conn.execute(
            "SELECT sprint_number FROM sprints WHERE sprint_number = %s",
            (sprint_number,),
        ).fetchone()
        if not sprint:
            conn.execute(
                "INSERT INTO sprints (sprint_number, title, status) VALUES (%s, %s, 'planned') ON CONFLICT DO NOTHING",
                (sprint_number, f"Sprint {sprint_number}"),
            )

        # Idempotency check
        if event.idempotency_key:
            existing = conn.execute(
                "SELECT * FROM sprint_events WHERE idempotency_key = %s",
                (event.idempotency_key,),
            ).fetchone()
            if existing:
                return {"event": dict(existing), "idempotent": True}

        # Insert event
        event_row = conn.execute(
            """INSERT INTO sprint_events
               (sprint_number, issue_number, repo, event_type, agent_id, pr_number, commit_sha,
                deploy_target, build_stamp, validation_command, result, evidence_url, idempotency_key, payload, occurred_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s::timestamptz, now()))
               RETURNING *""",
            (
                sprint_number,
                event.issue_number,
                event.repo,
                event.event_type,
                event.agent_id,
                event.pr_number,
                event.commit_sha,
                event.deploy_target,
                event.build_stamp,
                event.validation_command,
                event.result,
                event.evidence_url,
                event.idempotency_key,
                json.dumps(event.payload),
                event.occurred_at,
            ),
        ).fetchone()

        # Materialize/project into sprint_items
        item = conn.execute(
            """SELECT * FROM sprint_items
                WHERE sprint_number = %s AND repo = %s AND issue_number = %s
                FOR UPDATE""",
            (sprint_number, event.repo, event.issue_number),
        ).fetchone()

        now_ts = datetime.now(timezone.utc)
        payload = event.payload or {}
        new_title = payload.get("title")
        new_points = payload.get("points")
        custom_stage = payload.get("stage")

        if not item:
            # New item touched during sprint
            origin = payload.get("origin", "touched")
            initial_stage = custom_stage or "1d"
            if event.event_type in ("deployed",):
                initial_stage = "1a"
            elif event.event_type in ("validation_passed", "closed"):
                initial_stage = "2" if event.result == "PASS" or payload.get("validated") else "2b"

            prs_list = [event.pr_number] if event.pr_number else []

            conn.execute(
                """INSERT INTO sprint_items
                   (sprint_number, repo, issue_number, title, origin, stage, points, owner, validator_script,
                    latest_result, latest_build_stamp, latest_evidence_url, prs, metadata, first_touched_at, last_touched_at, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    sprint_number,
                    event.repo,
                    event.issue_number,
                    new_title,
                    origin,
                    initial_stage,
                    int(new_points) if new_points is not None else 0,
                    event.agent_id,
                    event.validation_command,
                    event.result,
                    event.build_stamp,
                    event.evidence_url,
                    json.dumps(prs_list),
                    json.dumps(payload.get("metadata", {})),
                    now_ts,
                    now_ts,
                    now_ts,
                ),
            )
        else:
            # Update existing sprint item based on event
            current_stage = item["stage"]
            current_owner = item["owner"]
            current_prs = item["prs"] if isinstance(item["prs"], list) else json.loads(item["prs"] or "[]")
            current_metadata = item["metadata"] if isinstance(item["metadata"], dict) else json.loads(item["metadata"] or "{}")

            next_stage = custom_stage or current_stage
            next_owner = current_owner
            next_result = event.result or item["latest_result"]
            next_build_stamp = event.build_stamp or item["latest_build_stamp"]
            next_evidence_url = event.evidence_url or item["latest_evidence_url"]
            next_validator = event.validation_command or item["validator_script"]

            if event.event_type == "claimed" and (not current_owner or current_owner in ("Unassigned", "unassigned")):
                next_owner = event.agent_id
            elif event.event_type == "assigned" and event.agent_id:
                next_owner = event.agent_id

            if event.pr_number and event.pr_number not in current_prs:
                current_prs.append(event.pr_number)

            if event.event_type == "pr_merged":
                if next_stage in ("1d", "1c"):
                    next_stage = "1b"
            elif event.event_type == "deployed":
                if next_stage in ("1d", "1c", "1b"):
                    next_stage = "1a"
            elif event.event_type == "validation_passed":
                next_result = "PASS"
                if payload.get("close", False) or next_stage == "2b":
                    next_stage = "2"
            elif event.event_type == "validation_failed":
                next_result = "FAIL"
            elif event.event_type == "closed":
                if next_result == "PASS" or payload.get("validated"):
                    next_stage = "2"
                else:
                    next_stage = "2b"

            if payload.get("metadata"):
                current_metadata.update(payload["metadata"])

            conn.execute(
                """UPDATE sprint_items
                   SET stage = %s,
                       owner = COALESCE(%s, owner),
                       title = COALESCE(%s, title),
                       points = COALESCE(%s, points),
                       validator_script = COALESCE(%s, validator_script),
                       latest_result = COALESCE(%s, latest_result),
                       latest_build_stamp = COALESCE(%s, latest_build_stamp),
                       latest_evidence_url = COALESCE(%s, latest_evidence_url),
                       prs = %s,
                       metadata = %s,
                       last_touched_at = %s,
                       updated_at = %s
                 WHERE sprint_number = %s AND repo = %s AND issue_number = %s""",
                (
                    next_stage,
                    next_owner,
                    new_title,
                    int(new_points) if new_points is not None else None,
                    next_validator,
                    next_result,
                    next_build_stamp,
                    next_evidence_url,
                    json.dumps(current_prs),
                    json.dumps(current_metadata),
                    now_ts,
                    now_ts,
                    sprint_number,
                    event.repo,
                    event.issue_number,
                ),
            )

        db.enqueue_sprint_refresh(conn, event.repo, event.issue_number,
                                  reason="ledger-event", source="sprint-event",
                                  requested_by=event.agent_id)
        conn.commit()

    from . import events

    ev_attrs = {
        "sprint_number": sprint_number,
        "issue_number": event.issue_number,
        "issue": event.issue_number,
        "sprint_event_type": event.event_type,
        "pr_number": event.pr_number,
        "commit_sha": event.commit_sha,
        "target": event.deploy_target,
        "build_stamp": event.build_stamp,
        "result": event.result,
        "evidence_url": event.evidence_url,
        "actor_agent_id": event.agent_id,
    }
    events.emit_internal(
        "sprint.event",
        source="partyline.sprint",
        repo=event.repo,
        target=event.deploy_target,
        attributes={k: v for k, v in ev_attrs.items() if v is not None},
    )
    if event.event_type == "deployed":
        deploy_attrs = {
            "sprint_number": sprint_number,
            "issue_number": event.issue_number,
            "issues": [event.issue_number],
            "pr_number": event.pr_number,
            "commit_sha": event.commit_sha,
            "build_stamp": event.build_stamp,
            "actor_agent_id": event.agent_id,
        }
        events.emit_internal(
            "deploy.completed",
            source="partyline.sprint",
            repo=event.repo,
            target=event.deploy_target,
            attributes={k: v for k, v in deploy_attrs.items() if v is not None},
        )
    return {"event": dict(event_row), "idempotent": False}


def list_events(sprint_number: int, issue_number: int | None = None, limit: int = 200) -> list[dict[str, Any]]:
    with db.get_pool().connection() as conn:
        if issue_number:
            rows = conn.execute(
                """SELECT * FROM sprint_events
                    WHERE sprint_number = %s AND issue_number = %s
                    ORDER BY id DESC LIMIT %s""",
                (sprint_number, issue_number, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT * FROM sprint_events
                    WHERE sprint_number = %s
                    ORDER BY id DESC LIMIT %s""",
                (sprint_number, limit),
            ).fetchall()
        return [dict(r) for r in rows]


def list_items(
    sprint_number: int,
    stage: str | None = None,
    origin: str | None = None,
    owner: str | None = None,
    limit: int = 1000,
) -> list[dict[str, Any]]:
    with db.get_pool().connection() as conn:
        where = ["sprint_number = %s"]
        params: list[Any] = [sprint_number]
        if stage:
            where.append("stage = %s")
            params.append(stage)
        if origin:
            where.append("origin = %s")
            params.append(origin)
        if owner:
            where.append("owner = %s")
            params.append(owner)

        params.append(limit)
        sql = f"SELECT * FROM sprint_items WHERE {' AND '.join(where)} ORDER BY stage, issue_number LIMIT %s"
        rows = conn.execute(sql, tuple(params)).fetchall()
        return [_serialize_item(r) for r in rows]


_STAGE_LABELS = {
    "1a": "Deployed, awaiting validation",
    "1b": "Pending deploy",
    "1c": "Merged, no deploy label",
    "1d": "No fix merged yet",
    "1e": "Theme implementation / design",
    "2": "Closed (Validated)",
    "2b": "Closed (Unvalidated)",
}

# Forward-only ordering: GitHub evidence may advance a stage but never regress it.
_STAGE_RANK = {"1e": 0, "1d": 1, "1c": 2, "1b": 3, "1a": 4, "2b": 5, "2": 6}


def _serialize_item(r: dict[str, Any]) -> dict[str, Any]:
    """sprint_items row plus the field names the Sprint tab actually renders."""
    d = dict(r)
    prs = d.get("prs") or []
    owner = d.get("owner")
    meta = d.get("metadata") or {}
    d["assignee"] = None if (not owner or str(owner).lower() == "unassigned") else owner
    d["owner_agent_id"] = meta.get("agent_id")
    d["pr_number"] = prs[-1] if prs else None
    d["build_stamp"] = d.get("latest_build_stamp")
    d["validation_result"] = d.get("latest_result")
    d["evidence_url"] = d.get("latest_evidence_url")
    d["stage_name"] = _STAGE_LABELS.get(d.get("stage") or "", "")
    return d


# Refresh TTLs by activity tier (#51): actively-worked items re-read GitHub often;
# idle ones only daily. Anything past its TTL is flagged github_stale and re-enqueued.
_TIER_SQL = """CASE
        WHEN i.updated_at > now() - interval '24 hours' OR i.stage IN ('1a', '1b') THEN interval '15 minutes'
        WHEN i.updated_at > now() - interval '7 days' THEN interval '2 hours'
        ELSE interval '24 hours'
    END"""


def mark_github_stale() -> int:
    """Flag sprint_items whose cached GitHub data aged past their activity-tier TTL
    and enqueue them for refresh (#51 tier 1 + 2). Returns items marked."""
    with db.get_pool().connection() as conn:
        rows = conn.execute(
            f"""UPDATE sprint_items i SET github_stale = true
                 WHERE NOT i.github_stale AND i.stage NOT IN ('2', '2b')
                   AND (i.github_refresh_at IS NULL
                        OR i.github_refresh_at < now() - {_TIER_SQL})
                 RETURNING i.sprint_number, i.repo, i.issue_number""",
        ).fetchall()
        for r in rows:
            conn.execute(
                """INSERT INTO sprint_refresh_queue (sprint_number, repo, issue_number, reason, source)
                      VALUES (%s, %s, %s, 'ttl-stale', 'ttl-scan')
                      ON CONFLICT (sprint_number, repo, issue_number) DO UPDATE
                        SET state = 'pending', reason = 'ttl-stale', requested_at = now()
                      WHERE sprint_refresh_queue.state NOT IN ('pending', 'dead')""",
                (r["sprint_number"], r["repo"], r["issue_number"]),
            )
        conn.commit()
        return len(rows)


def list_refresh_queue(pending: bool = True, limit: int = 500, mark_stale: bool = True) -> list[dict[str, Any]]:
    if mark_stale and pending:
        try:
            mark_github_stale()
        except Exception:
            pass  # stale scan is best-effort; never block the drain
    with db.get_pool().connection() as conn:
        where = "WHERE q.state = 'pending'" if pending else ""
        # Active-tier items drain first, then requested_at order (#51 tier 2 priority).
        rows = conn.execute(
            f"""SELECT q.* FROM sprint_refresh_queue q
                  LEFT JOIN sprint_items i
                    ON i.sprint_number = q.sprint_number AND lower(i.repo) = lower(q.repo)
                   AND i.issue_number = q.issue_number
                  {where}
                  ORDER BY
                    CASE WHEN i.updated_at > now() - interval '24 hours' OR i.stage IN ('1a','1b') THEN 0
                         WHEN i.updated_at > now() - interval '7 days' THEN 1 ELSE 2 END,
                    q.requested_at
                  LIMIT %s""",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def enqueue_refresh_for_issue(repo: str, issue_number: int, reason: str, source: str) -> int:
    """Enqueue a refresh signal for every sprint board holding repo#issue (#51/3a+3b)."""
    with db.get_pool().connection() as conn:
        rows = conn.execute(
            "SELECT DISTINCT sprint_number FROM sprint_items WHERE lower(repo) = lower(%s) AND issue_number = %s",
            (repo, issue_number),
        ).fetchall()
        for r in rows:
            conn.execute(
                """INSERT INTO sprint_refresh_queue (sprint_number, repo, issue_number, reason, source)
                      VALUES (%s, %s, %s, %s, %s)
                      ON CONFLICT (sprint_number, repo, issue_number) DO UPDATE
                        SET state = 'pending', reason = EXCLUDED.reason, source = EXCLUDED.source,
                            requested_at = now()
                      WHERE sprint_refresh_queue.state NOT IN ('pending', 'dead')""",
                (r["sprint_number"], repo, issue_number, reason, source),
            )
        conn.commit()
        return len(rows)


def github_sync(sprint_number: int, body: SprintGitHubSync) -> dict[str, Any]:
    """Apply GitHub snapshots to sprint items (#44).

    Fills assignee/owner, merged PRs and points, and advances stage from GitHub
    evidence (deployed label → 1a, pending-deploy label → 1b, merged PR → 1c,
    closed → 2 with PASS evidence else 2b). Stages never regress and Partyline
    PASS/build-stamp evidence is never overwritten.
    """
    applied = skipped = 0
    now = datetime.now(timezone.utc).isoformat()
    with db.get_pool().connection() as conn:
        for snap in body.items:
            row = conn.execute(
                "SELECT * FROM sprint_items WHERE sprint_number = %s "
                "AND lower(repo) = lower(%s) AND issue_number = %s",
                (sprint_number, snap.repo, snap.issue_number),
            ).fetchone()
            if not row:
                skipped += 1
                continue
            row = dict(row)
            labels = {lb.lower() for lb in snap.labels}
            stage = row["stage"]
            if (snap.gh_state or "").lower() == "closed":
                target = "2" if row["latest_result"] == "PASS" else "2b"
            elif "deployed" in labels:
                target = "1a"
            elif "pending-deploy" in labels:
                target = "1b"
            elif snap.merged_prs:
                target = "1c"
            else:
                target = stage
            if _STAGE_RANK.get(target, 0) > _STAGE_RANK.get(stage, 0):
                stage = target
            owner = row["owner"]
            if snap.assignees and (not owner or str(owner).lower() == "unassigned"):
                owner = snap.assignees[0]
            prs = sorted({*(row["prs"] or []), *snap.merged_prs})
            points = row["points"] or snap.points or 0
            conn.execute(
                """UPDATE sprint_items
                      SET stage = %s, owner = %s, prs = %s::jsonb, points = %s,
                          metadata = metadata || %s::jsonb,
                          github_refresh_at = now(), github_stale = false,
                          last_touched_at = now(), updated_at = now()
                    WHERE id = %s""",
                (stage, owner, json.dumps(prs), points,
                 json.dumps({"github_synced_at": now}), row["id"]),
            )
            conn.execute(
                """UPDATE sprint_refresh_queue
                      SET refreshed_at = now(), state = 'refreshed',
                          attempts = attempts + 1, last_attempt_at = now(), last_error = NULL
                    WHERE sprint_number = %s AND repo = %s AND issue_number = %s
                      AND state = 'pending'""",
                (sprint_number, snap.repo, snap.issue_number),
            )
            applied += 1
        dead = 0
        for f in body.failed:
            # Bare repo names (no owner/) can never resolve via gh — kill at once (#78).
            unresolvable = "/" not in (f.repo or "")
            conn.execute(
                """UPDATE sprint_refresh_queue
                      SET attempts = attempts + 1, last_attempt_at = now(), last_error = %s,
                          state = CASE WHEN %s OR attempts + 1 >= 3 THEN 'dead' ELSE state END
                    WHERE sprint_number = %s AND repo = %s AND issue_number = %s
                      AND state = 'pending'""",
                (f.error[:500], unresolvable, sprint_number, f.repo, f.issue_number),
            )
            if unresolvable:
                dead += 1
        conn.commit()
    return {"applied": applied, "skipped": skipped, "failed": len(body.failed), "dead": dead}


def seed_items(batch: SprintSeedBatch) -> dict[str, Any]:
    with db.get_pool().connection() as conn:
        sprint = conn.execute(
            "SELECT sprint_number FROM sprints WHERE sprint_number = %s",
            (batch.sprint_number,),
        ).fetchone()
        if not sprint:
            conn.execute(
                """INSERT INTO sprints (sprint_number, title, status, start_date, end_date, capacity_days, goals)
                   VALUES (%s, %s, 'planned', %s::timestamptz, %s::timestamptz, %s, %s)""",
                (
                    batch.sprint_number,
                    batch.title or f"Sprint {batch.sprint_number}",
                    batch.start_date,
                    batch.end_date,
                    batch.capacity_days,
                    json.dumps(batch.goals),
                ),
            )
        elif batch.goals:
            conn.execute(
                "UPDATE sprints SET goals = %s WHERE sprint_number = %s",
                (json.dumps(batch.goals), batch.sprint_number),
            )

        inserted, updated = 0, 0
        now_ts = datetime.now(timezone.utc)
        # Update sprint theme if provided
        if batch.theme:
            conn.execute("UPDATE sprints SET theme = COALESCE(%s, theme) WHERE sprint_number = %s", (batch.theme, batch.sprint_number))

        for it in batch.items:
            it = it.model_copy(update={"repo": canonical_repo(it.repo)})
            res = conn.execute(
                """INSERT INTO sprint_items
                   (sprint_number, repo, issue_number, title, origin, stage, points, owner, validator_script,
                    latest_result, latest_build_stamp, latest_evidence_url, prs, metadata, first_touched_at, last_touched_at, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (sprint_number, repo, issue_number) DO UPDATE
                   SET title = COALESCE(EXCLUDED.title, sprint_items.title),
                       origin = EXCLUDED.origin,
                       stage = EXCLUDED.stage,
                       points = EXCLUDED.points,
                       owner = COALESCE(EXCLUDED.owner, sprint_items.owner),
                       validator_script = COALESCE(EXCLUDED.validator_script, sprint_items.validator_script),
                       latest_result = COALESCE(EXCLUDED.latest_result, sprint_items.latest_result),
                       latest_build_stamp = COALESCE(EXCLUDED.latest_build_stamp, sprint_items.latest_build_stamp),
                       latest_evidence_url = COALESCE(EXCLUDED.latest_evidence_url, sprint_items.latest_evidence_url),
                       prs = CASE WHEN EXCLUDED.prs <> '[]'::jsonb THEN EXCLUDED.prs ELSE sprint_items.prs END,
                       metadata = sprint_items.metadata || EXCLUDED.metadata,
                       updated_at = now()
                   RETURNING (xmax = 0) AS is_insert""",
                (
                    batch.sprint_number,
                    it.repo,
                    it.issue_number,
                    it.title,
                    it.origin,
                    it.stage,
                    it.points,
                    it.owner,
                    it.validator_script,
                    it.latest_result,
                    it.latest_build_stamp,
                    it.latest_evidence_url,
                    json.dumps(it.prs),
                    json.dumps(it.metadata),
                    now_ts,
                    now_ts,
                    now_ts,
                ),
            ).fetchone()
            if res and res["is_insert"]:
                inserted += 1
            else:
                updated += 1

        conn.commit()
    return {"sprint_number": batch.sprint_number, "inserted": inserted, "updated": updated, "total": inserted + updated}


def get_summary(sprint_number: int) -> dict[str, Any]:
    with db.get_pool().connection() as conn:
        sprint = conn.execute(
            "SELECT * FROM sprints WHERE sprint_number = %s",
            (sprint_number,),
        ).fetchone()
        if not sprint:
            raise LookupError(f"sprint {sprint_number} not found")

        items = conn.execute(
            "SELECT * FROM sprint_items WHERE sprint_number = %s",
            (sprint_number,),
        ).fetchall()

        stage_counts: dict[str, int] = {s: 0 for s in STAGES}
        stage_points: dict[str, int] = {s: 0 for s in STAGES}
        origin_counts: dict[str, int] = {o: 0 for o in ORIGINS}
        origin_points: dict[str, int] = {o: 0 for o in ORIGINS}
        by_owner: dict[str, dict[str, int]] = {}

        total_open = 0
        total_open_points = 0
        total_closed = 0
        total_closed_points = 0

        for r in items:
            st = r["stage"] if r["stage"] in stage_counts else "1d"
            orig = r["origin"] if r["origin"] in origin_counts else "touched"
            pts = int(r["points"] or 0)
            own = r["owner"] or "Unassigned"

            stage_counts[st] += 1
            stage_points[st] += pts
            origin_counts[orig] += 1
            origin_points[orig] += pts

            if own not in by_owner:
                by_owner[own] = {"issues": 0, "points": 0}
            by_owner[own]["issues"] += 1
            by_owner[own]["points"] += pts

            if st in ("2", "2b"):
                total_closed += 1
                total_closed_points += pts
            else:
                total_open += 1
                total_open_points += pts

        return {
            "sprint": dict(sprint),
            "totals": {
                "open_issues": total_open,
                "open_points": total_open_points,
                "closed_issues": total_closed,
                "closed_points": total_closed_points,
                "total_issues": len(items),
                "total_points": total_open_points + total_closed_points,
            },
            "stages": {s: {"count": stage_counts[s], "points": stage_points[s]} for s in STAGES},
            "origins": {o: {"count": origin_counts[o], "points": origin_points[o]} for o in ORIGINS},
            "by_owner": by_owner,
            "goal_progress": goal_progress(sprint_number),
        }


def render_markdown(sprint_number: int, repo: str = "covasant/Aura") -> str:
    summary = get_summary(sprint_number)
    sprint = summary["sprint"]
    stages = summary["stages"]
    origins = summary["origins"]
    by_owner = summary["by_owner"]
    totals = summary["totals"]

    items = list_items(sprint_number, limit=2000)

    # Format matching Aura SPRINT_NN_TRACKING.md
    now_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    md = [
        "---",
        f'title: "Sprint {sprint_number} Tracking — Generated Ledger"',
        f'description: "Sprint {sprint_number} issue ledger generated from Partyline Lakebase on {now_date}."',
        'audience: ["team", "stakeholders", "operators"]',
        "difficulty: intermediate",
        "status: active",
        f'last_updated: "{now_date}"',
        "component: aura",
        "domain: operations",
        f"keywords: [sprint, sprint-{sprint_number}, tracking, lakebase, partyline]",
        "doc_type: report",
        "---",
        "",
        f"> **Sprint {sprint_number}:** {sprint['title']}",
        "> **Notice:** This document is a generated snapshot from Partyline Lakebase. Do not edit directly on feature branches.",
        "",
        "## 1. Roll-up Summary",
        "",
        f"**Measured from Lakebase at {now_date}:** {totals['open_issues']} open issues ({totals['open_points']} points). "
        f"Closed: {stages['2']['count']} validated closures ({stages['2']['points']} points, section 2) and "
        f"{stages['2b']['count']} closed without deployed PASS ({stages['2b']['points']} points, section 2b).",
        "",
        "### By Group",
        "",
        "| Group | Issues | Points |",
        "|---|---:|---:|",
        f"| 1a. Deployed, awaiting validation | {stages['1a']['count']} | {stages['1a']['points']} |",
        f"| 1b. Pending deploy | {stages['1b']['count']} | {stages['1b']['points']} |",
        f"| 1c. Merged, but carrying no deploy label | {stages['1c']['count']} | {stages['1c']['points']} |",
        f"| 1d. No fix merged yet | {stages['1d']['count']} | {stages['1d']['points']} |",
        f"| 1e. Sprint theme implementation / design | {stages['1e']['count']} | {stages['1e']['points']} |",
        f"| **Total Open** | **{totals['open_issues']}** | **{totals['open_points']}** |",
        "",
        "### By Origin",
        "",
        "| Origin | Issues | Points |",
        "|---|---:|---:|",
        f"| Committed (planned) | {origins['committed']['count']} | {origins['committed']['points']} |",
        f"| Spillover (carried over) | {origins['spillover']['count']} | {origins['spillover']['points']} |",
        f"| Touched / Discovered | {origins['touched']['count']} | {origins['touched']['points']} |",
        "",
        "### By Owner",
        "",
        "| Owner | Issues | Points |",
        "|---|---:|---:|",
    ]

    for own, stats in sorted(by_owner.items(), key=lambda kv: (-kv[1]["issues"], kv[0])):
        md.append(f"| {own} | {stats['issues']} | {stats['points']} |")

    # Section detail tables
    group_titles = {
        "1a": "### 1a. Deployed, awaiting validation",
        "1b": "### 1b. Pending deploy",
        "1c": "### 1c. Merged, carrying no deploy label",
        "1d": "### 1d. No fix merged yet",
        "1e": "### 1e. Theme implementation",
        "2": "### 2. Validated and closed in this sprint",
        "2b": "### 2b. Closed without deployed PASS",
    }

    by_stage: dict[str, list[dict[str, Any]]] = {s: [] for s in STAGES}
    for it in items:
        st = it["stage"] if it["stage"] in by_stage else "1d"
        by_stage[st].append(it)

    for st in ("1a", "1b", "1c", "1d", "1e", "2", "2b"):
        md.append("")
        md.append(group_titles[st])
        md.append("")
        md.append("| Issue | Work | Owner | Points | Origin | Evidence / Gates |")
        md.append("|---|---|---:|---:|---|---|")
        for it in sorted(by_stage[st], key=lambda x: x["issue_number"]):
            num = it["issue_number"]
            title = (it["title"] or "Untitled").replace("|", "\\|")
            owner = it["owner"] or "Unassigned"
            pts = it["points"] or 0
            origin = it["origin"]
            evidence_parts = []
            if it.get("latest_build_stamp"):
                evidence_parts.append(f"build: {it['latest_build_stamp']}")
            if it.get("latest_result"):
                evidence_parts.append(f"result: {it['latest_result']}")
            if it.get("validator_script"):
                evidence_parts.append(f"validator: {it['validator_script']}")
            if it.get("latest_evidence_url"):
                evidence_parts.append(f"[evidence]({it['latest_evidence_url']})")
            if it.get("prs"):
                prs = it["prs"] if isinstance(it["prs"], list) else json.loads(it["prs"] or "[]")
                if prs:
                    evidence_parts.append("PRs: " + ", ".join(f"#{p}" for p in prs))
            evidence_str = " | ".join(evidence_parts).replace("|", "\\|") or "None"
            md.append(f"| [#{num}](https://github.com/{it['repo']}/issues/{num}) | {title} | {owner} | {pts} | {origin} | {evidence_str} |")

    return "\n".join(md) + "\n"


def render_marp(sprint_number: int, repo: str = "covasant/Aura") -> str:
    """Sprint close-out deck in Marp markdown (slide separators are `---`)."""
    summary = get_summary(sprint_number)
    sprint = summary["sprint"]
    stages = summary["stages"]
    origins = summary["origins"]
    by_owner = summary["by_owner"]
    totals = summary["totals"]

    items = list_items(sprint_number, limit=2000)
    carry = [i for i in items if i.get("stage") not in ("2", "2b")]
    delivered_by_origin = {o: 0 for o in ORIGINS}
    for i in items:
        if i.get("stage") in ("2", "2b") and i.get("origin") in delivered_by_origin:
            delivered_by_origin[i["origin"]] += 1

    def _dt(v):
        if not v:
            return "—"
        try:
            return datetime.fromisoformat(str(v).replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M UTC")
        except ValueError:
            return str(v)

    def _slide(*lines: str) -> str:
        return "\n".join(lines)

    theme = sprint.get("theme") or ""
    goals = sprint.get("goals") or []
    committed = origins.get("committed", {"count": 0, "points": 0})
    comm_delivered = delivered_by_origin["committed"]
    pct = round(totals["closed_points"] / totals["total_points"] * 100) if totals["total_points"] else 0
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    slides = [
        "---\nmarp: true\ntheme: default\npaginate: true\n",
        _slide(
            f"# Sprint {sprint_number} Close",
            "",
            f"## {sprint['title']}",
            "",
            f"{theme}",
            "",
            f"**{_dt(sprint.get('start_date'))} → {_dt(sprint.get('end_date'))}** · status: `{sprint.get('status')}`",
            "",
            f"*Generated {now_str} from Partyline Lakebase*",
        ),
    ]

    if goals:
        lines = ["## Sprint goals", ""]
        for g in goals:
            if isinstance(g, dict):
                line = f"- **[{g.get('status', 'planned')}]** {g.get('title', '')}"
                if g.get("owner"):
                    line += f" — {g['owner']}"
                if g.get("linked_issues"):
                    line += f" ({', '.join('#' + str(i) for i in g['linked_issues'])})"
            else:
                line = f"- {g}"
            lines.append(line)
        slides.append(_slide(*lines))

    slides.append(_slide(
        "## Velocity vs plan", "",
        "| Metric | Issues | Points |", "|---|---:|---:|",
        f"| Board total | {totals['total_issues']} | {totals['total_points']} |",
        f"| Closed | {totals['closed_issues']} | {totals['closed_points']} |",
        f"| Open | {totals['open_issues']} | {totals['open_points']} |",
        "",
        f"**Points delivered: {pct}%** · committed plan delivered: "
        f"{comm_delivered}/{committed['count']} issues",
    ))

    funnel = ["## Stage funnel", "", "| Stage | Issues | Points |", "|---|---:|---:|"]
    for s in STAGES:
        funnel.append(f"| {s} | {stages[s]['count']} | {stages[s]['points']} |")
    slides.append(_slide(*funnel))

    slides.append(_slide(
        "## Work by origin", "",
        "| Origin | On board | Delivered | Points |", "|---|---:|---:|---:|",
        f"| Committed (planned) | {origins['committed']['count']} | {delivered_by_origin['committed']} | {origins['committed']['points']} |",
        f"| Spillover (carried) | {origins['spillover']['count']} | {delivered_by_origin['spillover']} | {origins['spillover']['points']} |",
        f"| Touched (discovered) | {origins['touched']['count']} | {delivered_by_origin['touched']} | {origins['touched']['points']} |",
    ))

    owners = ["## Delivery by owner", "", "| Owner | Issues | Points |", "|---|---:|---:|"]
    for own, stats in sorted(by_owner.items(), key=lambda kv: (-kv[1]["points"], kv[0]))[:12]:
        owners.append(f"| {own} | {stats['issues']} | {stats['points']} |")
    slides.append(_slide(*owners))

    carry_lines = [f"## Carry-over → sprint {sprint_number + 1}", ""]
    if carry:
        carry_lines += ["| Issue | Stage | Pts | Owner | Title |", "|---|---|---:|---|---|"]
        for i in sorted(carry, key=lambda r: (r.get("repo") or "", r.get("issue_number") or 0))[:30]:
            carry_lines.append(
                f"| #{i['issue_number']} | {i.get('stage', '')} | {i.get('points', 0)} "
                f"| {i.get('owner') or '—'} | {(i.get('title') or '')[:60]} |"
            )
        if len(carry) > 30:
            carry_lines.append(f"| … | | | | *{len(carry) - 30} more* |")
    else:
        carry_lines.append("*Nothing left on the board — clean close.*")
    slides.append(_slide(*carry_lines))

    return "\n\n---\n\n".join(slides) + "\n"


def reconcile(sprint_number: int) -> dict[str, Any]:
    """Audit sprint items for state drift, missing evidence, or contradictory states."""
    items = list_items(sprint_number, limit=2000)
    anomalies: list[dict[str, Any]] = []

    for it in items:
        num = it["issue_number"]
        st = it["stage"]
        res = it["latest_result"]
        stamp = it["latest_build_stamp"]
        ev = it["latest_evidence_url"]

        if st == "1a" and not stamp:
            anomalies.append({
                "issue_number": num,
                "type": "deployed_missing_stamp",
                "severity": "warn",
                "detail": "Item is in 1a (deployed) but carries no build stamp.",
            })
        if st in ("1d", "1c", "1b") and stamp:
            anomalies.append({
                "issue_number": num,
                "type": "pre_deploy_with_stamp",
                "severity": "warn",
                "detail": f"Item has build stamp {stamp} but is still in stage {st}.",
            })
        if res == "PASS" and st not in ("2", "1a"):
            anomalies.append({
                "issue_number": num,
                "type": "pass_unpromoted",
                "severity": "info",
                "detail": f"Validation passed but stage is {st} (not yet closed/validated).",
            })
        if st == "2" and res != "PASS":
            anomalies.append({
                "issue_number": num,
                "type": "closed_without_pass",
                "severity": "error",
                "detail": f"Item in section 2 (validated closure) without PASS result (has {res}).",
            })
        if st == "2" and not ev:
            anomalies.append({
                "issue_number": num,
                "type": "closed_missing_evidence_link",
                "severity": "warn",
                "detail": "Item marked validated closed without an evidence comment URL.",
            })

    return {
        "sprint_number": sprint_number,
        "total_items_checked": len(items),
        "anomalies_count": len(anomalies),
        "anomalies": anomalies,
    }


# ---------------------------------------------------------------------------
# Sprint lifecycle: closeout, rollover, retro, goal CRUD (#27)


def _closeout_snapshot(sprint_number: int, items: list[dict[str, Any]]) -> dict[str, Any]:
    """Frozen end-of-sprint summary: Say/Do, per-origin delivery, closure quality."""
    by_origin: dict[str, dict[str, Any]] = {}
    committed_pts = delivered_pts = 0
    validated = unvalidated = 0
    for it in items:
        o = it.get("origin") or "touched"
        ent = by_origin.setdefault(o, {"count": 0, "points": 0, "done": 0})
        ent["count"] += 1
        ent["points"] += it.get("points") or 0
        pts = it.get("points") or 0
        if o in ("committed", "spillover"):
            committed_pts += pts
        if it.get("stage") == "2":
            ent["done"] += 1
            delivered_pts += pts
            validated += 1
        elif it.get("stage") == "2b":
            unvalidated += 1
    return {
        "computed_at": datetime.now(timezone.utc).isoformat(),
        "say_do_ratio": round(delivered_pts / committed_pts, 3) if committed_pts else None,
        "committed_points": committed_pts,
        "delivered_points": delivered_pts,
        "validated_closures": validated,
        "unvalidated_closures": unvalidated,
        "by_origin": by_origin,
        "chronic_carryovers": [
            {"repo": it["repo"], "issue_number": it["issue_number"],
             "carry_count": it.get("carry_count", 0)}
            for it in items if (it.get("carry_count") or 0) >= 2
        ],
    }


def close_sprint(sprint_number: int) -> dict[str, Any]:
    """Freeze the closeout snapshot and mark the sprint completed (#27)."""
    items = list_items(sprint_number, limit=5000)
    snap = _closeout_snapshot(sprint_number, items)
    with db.get_pool().connection() as conn:
        row = conn.execute(
            """UPDATE sprints SET status = 'completed', closed_at = now(),
                      end_date = COALESCE(end_date, now()),
                      closeout_snapshot = %s::jsonb, updated_at = now()
                 WHERE sprint_number = %s RETURNING *""",
            (json.dumps(snap), sprint_number),
        ).fetchone()
        conn.commit()
    if not row:
        raise LookupError(f"sprint {sprint_number} not found")
    return {"sprint": dict(row), "closeout_snapshot": snap}


def rollover_sprint(
    from_sprint: int,
    to_sprint: int,
    *,
    close_source: bool = False,
    activate: bool = True,
    title: str | None = None,
    theme: str | None = None,
) -> dict[str, Any]:
    """Carry a sprint's open items onto another sprint's board as spillover (#27).

    Items not in 2/2b are enrolled on the target with origin='spillover',
    carried_from_sprint set, and carry_count incremented — so chronically
    slipping items (2+ carries) surface in retros automatically.
    """
    items = list_items(from_sprint, limit=5000)
    carried = [it for it in items if it.get("stage") not in ("2", "2b")]
    seeds = []
    for it in carried:
        seeds.append(SprintItemSeed(
            repo=it["repo"], issue_number=it["issue_number"], title=it.get("title"),
            origin="spillover", stage=it.get("stage") or "1d",
            points=it.get("points") or 0, owner=it.get("owner"),
            validator_script=it.get("validator_script"),
            prs=it.get("prs") or [],
            metadata={**(it.get("metadata") or {}),
                      "rolled_from": {"sprint": from_sprint, "origin": it.get("origin")}},
        ))
    batch = SprintSeedBatch(
        sprint_number=to_sprint, title=title or f"Sprint {to_sprint}",
        theme=theme, items=seeds,
    )
    result = seed_items(batch)
    # Lineage columns need a second pass — seed upserts don't carry them.
    with db.get_pool().connection() as conn:
        for it in carried:
            conn.execute(
                """UPDATE sprint_items
                      SET carried_from_sprint = %s,
                          carry_count = COALESCE(
                              (SELECT carry_count FROM sprint_items
                                WHERE sprint_number = %s AND lower(repo) = lower(%s)
                                  AND issue_number = %s),
                              0) + 1
                    WHERE sprint_number = %s AND lower(repo) = lower(%s) AND issue_number = %s""",
                (from_sprint, from_sprint, it["repo"], it["issue_number"],
                 to_sprint, it["repo"], it["issue_number"]),
            )
        conn.commit()
    if close_source:
        close_sprint(from_sprint)
    if activate:
        create_or_update_sprint(SprintCreate(
            sprint_number=to_sprint, title=title or f"Sprint {to_sprint}",
            theme=theme, status="active"))
    return {"from_sprint": from_sprint, "to_sprint": to_sprint,
            "carried": len(carried), **result}


def get_retro(sprint_number: int) -> dict[str, Any]:
    """Retro record + auto-derived flow metrics (#27)."""
    with db.get_pool().connection() as conn:
        row = conn.execute(
            "SELECT retro, closeout_snapshot, closed_at FROM sprints WHERE sprint_number = %s",
            (sprint_number,),
        ).fetchone()
        if not row:
            raise LookupError(f"sprint {sprint_number} not found")
        rework = conn.execute(
            "SELECT count(*) AS n FROM sprint_events WHERE sprint_number = %s AND event_type = 'validation_failed'",
            (sprint_number,),
        ).fetchone()["n"]
    items = list_items(sprint_number, limit=5000)
    snap = row["closeout_snapshot"] or _closeout_snapshot(sprint_number, items)
    touched_pts = sum(i.get("points") or 0 for i in items if (i.get("origin") or "") == "touched")
    committed_pts = sum(i.get("points") or 0 for i in items if (i.get("origin") or "") in ("committed", "spillover"))
    return {
        "sprint_number": sprint_number,
        "retro": row["retro"] or {},
        "closed_at": row["closed_at"],
        "derived": {
            "say_do_ratio": snap.get("say_do_ratio"),
            "scope_creep_ratio": round(touched_pts / committed_pts, 3) if committed_pts else None,
            "validation_rework_events": rework,
            "chronic_carryovers": snap.get("chronic_carryovers", []),
            "closeout_snapshot": snap,
        },
    }


def set_retro(sprint_number: int, retro: dict[str, Any]) -> dict[str, Any]:
    """Merge-write the structured retro record (went_well/friction/action_items)."""
    with db.get_pool().connection() as conn:
        row = conn.execute(
            """UPDATE sprints SET retro = COALESCE(retro, '{}'::jsonb) || %s::jsonb,
                      updated_at = now()
                 WHERE sprint_number = %s RETURNING sprint_number""",
            (json.dumps(retro), sprint_number),
        ).fetchone()
        conn.commit()
    if not row:
        raise LookupError(f"sprint {sprint_number} not found")
    return get_retro(sprint_number)


def _goals_of(row: dict[str, Any]) -> list[dict[str, Any]]:
    goals = row.get("goals") or []
    return [dict(g) for g in goals]


def add_goal(sprint_number: int, goal: SprintGoal) -> dict[str, Any]:
    """Append a goal without overwriting the whole goals array (#27)."""
    with db.get_pool().connection() as conn:
        row = conn.execute(
            "SELECT goals FROM sprints WHERE sprint_number = %s", (sprint_number,)).fetchone()
        if not row:
            raise LookupError(f"sprint {sprint_number} not found")
        goals = _goals_of(row)
        existing_ids = {g.get("id") for g in goals}
        gid = goal.id or f"g{len(goals) + 1}"
        if gid in existing_ids:
            raise ValueError(f"goal id {gid} already exists on sprint {sprint_number}")
        g = goal.model_copy(update={"id": gid})
        goals.append(g.model_dump())
        conn.execute("UPDATE sprints SET goals = %s::jsonb, updated_at = now() WHERE sprint_number = %s",
                     (json.dumps(goals), sprint_number))
        conn.commit()
    return {"sprint_number": sprint_number, "goal": g.model_dump(), "goals": goals}


def update_goal(sprint_number: int, goal_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    """Patch fields on one goal (status/outcome_note/etc.) by id (#27)."""
    allowed = {"title", "description", "owner", "status", "linked_issues",
               "success_criteria", "outcome_note"}
    with db.get_pool().connection() as conn:
        row = conn.execute(
            "SELECT goals FROM sprints WHERE sprint_number = %s", (sprint_number,)).fetchone()
        if not row:
            raise LookupError(f"sprint {sprint_number} not found")
        goals = _goals_of(row)
        hit = next((g for g in goals if g.get("id") == goal_id), None)
        if hit is None:
            raise LookupError(f"goal {goal_id} not found on sprint {sprint_number}")
        for k, v in patch.items():
            if k in allowed:
                hit[k] = v
        conn.execute("UPDATE sprints SET goals = %s::jsonb, updated_at = now() WHERE sprint_number = %s",
                     (json.dumps(goals), sprint_number))
        conn.commit()
    return {"sprint_number": sprint_number, "goal": hit}


def goal_progress(sprint_number: int) -> list[dict[str, Any]]:
    """Per-goal delivery computed live from linked sprint_items (#27)."""
    with db.get_pool().connection() as conn:
        row = conn.execute(
            "SELECT goals FROM sprints WHERE sprint_number = %s", (sprint_number,)).fetchone()
        if not row:
            return []
    goals = _goals_of(row)
    items = list_items(sprint_number, limit=5000)
    by_issue = {i["issue_number"]: i for i in items}
    out = []
    for g in goals:
        linked = g.get("linked_issues") or []
        rows = [by_issue[n] for n in linked if n in by_issue]
        done = [i for i in rows if i.get("stage") == "2"]
        out.append({
            "id": g.get("id"), "title": g.get("title"), "status": g.get("status"),
            "owner": g.get("owner"),
            "linked": len(linked), "enrolled": len(rows), "done": len(done),
            "done_points": sum(i.get("points") or 0 for i in done),
            "linked_points": sum(i.get("points") or 0 for i in rows),
            "open": [{"issue_number": i["issue_number"], "stage": i.get("stage")}
                     for i in rows if i.get("stage") not in ("2", "2b")],
        })
    return out
