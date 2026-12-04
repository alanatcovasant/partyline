"""Sprint operational tracking: sprints, append-only events, live materialized state,
and markdown snapshot rendering.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field

from . import db
from .repo_identity import canonical_repo, stage_rank

log = logging.getLogger("partyline.sprint")

STAGES = ("1a", "1b", "1c", "1d", "1e", "2", "2b")
ORIGINS = ("committed", "spillover", "touched")

# The Sprint tab labels stages by workflow position. Keep this in sync with the UI.
STAGE_NAMES = {
    "1a": "Deployed, awaiting validation",
    "1b": "Pending deploy",
    "1c": "Merged, no deploy label",
    "1d": "No fix merged yet",
    "1e": "Theme implementation / design",
    "2": "Validated and closed",
    "2b": "Closed without deployed PASS",
}

ISSUE_REF_RE = re.compile(r"(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+))?#(\d+)")


def extract_issue_refs(text: str | None, default_repo: str | None = None) -> list[tuple[str, int]]:
    """Pull issue references out of free text: ``owner/repo#12`` or a bare ``#12``.

    A bare ``#12`` only counts when a ``default_repo`` is known (the message's repo), so
    chatter about an unrelated PR does not enqueue a random sprint row.
    """
    if not text:
        return []
    out: list[tuple[str, int]] = []
    for match in ISSUE_REF_RE.finditer(text):
        repo, number = match.group(1), int(match.group(2))
        if repo:
            out.append((repo, number))
        elif default_repo:
            out.append((default_repo, number))
    return list(dict.fromkeys(out))



class SprintCreate(BaseModel):
    sprint_number: int = Field(ge=1)
    title: str = Field(min_length=1, max_length=500)
    start_date: str | None = None
    end_date: str | None = None
    status: str = Field("active", max_length=32)
    capacity_days: float | None = None
    goals: list[dict[str, Any]] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SprintEventCreate(BaseModel):
    issue_number: int = Field(ge=1)
    repo: str = Field(min_length=1, max_length=200)
    event_type: str = Field(min_length=1, max_length=64)
    agent_id: str | None = Field(None, max_length=200)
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


class SprintSeedBatch(BaseModel):
    sprint_number: int = Field(ge=1)
    title: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    capacity_days: float | None = None
    goals: list[dict[str, Any]] = Field(default_factory=list)
    items: list[SprintItemSeed] = Field(default_factory=list)



def _json_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            v = json.loads(value)
            return v if isinstance(v, list) else []
        except Exception:
            return []
    return []


def _json_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            v = json.loads(value)
            return v if isinstance(v, dict) else {}
        except Exception:
            return {}
    return {}


def _stage_name(stage: str | None) -> str:
    return STAGE_NAMES.get(stage or "", stage or "")


def _item_out(row: dict[str, Any]) -> dict[str, Any]:
    """Shape a sprint_items row for the API/UI.

    The Sprint tab reads assignee/owner_agent_id/validation_result/build_stamp/evidence_url
    and pr_number; the DB stores owner/latest_result/latest_build_stamp/latest_evidence_url
    and prs[]. Expose both names so older/newer clients render the same row.
    """
    it = dict(row)
    prs = _json_list(it.get("prs"))
    owner = it.get("owner")
    owner_s = str(owner) if owner else ""
    meta = _json_dict(it.get("metadata"))
    owner_agent_id = meta.get("owner_agent_id")
    assignee = meta.get("assignee") or it.get("assignee")
    if not assignee:
        if owner_agent_id:
            assignee = meta.get("github_assignee")
        elif "@" not in owner_s and " " not in owner_s and "_" in owner_s and owner_s.lower() == owner_s:
            owner_agent_id = owner_s
            assignee = meta.get("github_assignee")
        else:
            assignee = owner
    it["owner"] = owner
    it["assignee"] = assignee
    it["owner_agent_id"] = owner_agent_id
    stage = it.get("stage")
    result = it.get("latest_result")
    stage_name = _stage_name(stage)
    # Make "validated but not closed" unmistakable to avoid re-validation waste.
    if result == "PASS" and stage not in ("2", "2b"):
        stage_name = f"{stage_name} (PASS — awaiting GitHub closure)"
    elif result == "FAIL" and stage not in ("2", "2b"):
        stage_name = f"{stage_name} (FAIL — needs fix/revalidation)"
    it["stage_name"] = stage_name
    it["validation_result"] = result
    it["build_stamp"] = it.get("latest_build_stamp")
    it["evidence_url"] = it.get("latest_evidence_url")
    it["prs"] = prs
    it["pr_number"] = prs[-1] if prs else it.get("pr_number")
    it["branch"] = it.get("branch") or meta.get("branch")
    it["commit_sha"] = it.get("commit_sha") or meta.get("commit_sha")
    it["deploy_target"] = it.get("deploy_target") or meta.get("deploy_target")
    return it


def _issue_ref(repo: str, issue_number: int) -> str:
    return f"issue:{canonical_repo(repo).lower()}#{issue_number}"


def _active_sprint_numbers(conn) -> list[int]:
    rows = conn.execute(
        "SELECT sprint_number FROM sprints WHERE status = 'active' ORDER BY sprint_number DESC"
    ).fetchall()
    if rows:
        return [int(r["sprint_number"]) for r in rows]
    row = conn.execute("SELECT sprint_number FROM sprints ORDER BY sprint_number DESC LIMIT 1").fetchone()
    return [int(row["sprint_number"])] if row else []


def enqueue_refresh(conn, repo: str, issue_number: int, *, reason: str, source: str, requested_by: str | None = None,
                    sprint_number: int | None = None) -> list[dict[str, Any]]:
    """Coalesce a refresh request for an issue into the active sprint queue(s).

    Safe to call inside an existing transaction (uses the caller's connection).
    Returns the queued/updated rows (possibly empty when no sprint exists).
    """
    repo = canonical_repo(repo)
    nums = [sprint_number] if sprint_number is not None else _active_sprint_numbers(conn)
    out: list[dict[str, Any]] = []
    for num in nums:
        row = conn.execute(
            """INSERT INTO sprint_refresh_queue
                   (sprint_number, repo, issue_number, reason, source, requested_by, requested_at, state)
               VALUES (%s, %s, %s, %s, %s, %s, now(), 'pending')
               ON CONFLICT (sprint_number, repo, issue_number) DO UPDATE
               SET reason = EXCLUDED.reason,
                   source = EXCLUDED.source,
                   requested_by = COALESCE(EXCLUDED.requested_by, sprint_refresh_queue.requested_by),
                   requested_at = now(),
                   state = CASE WHEN sprint_refresh_queue.state = 'running' THEN sprint_refresh_queue.state ELSE 'pending' END,
                   last_error = CASE WHEN sprint_refresh_queue.state = 'running' THEN sprint_refresh_queue.last_error ELSE NULL END
               RETURNING *""",
            (num, repo, issue_number, reason, source, requested_by),
        ).fetchone()
        if row:
            out.append(dict(row))
    return out


def enqueue_refresh_refs(refs: list[tuple[str, int]], *, reason: str, source: str, requested_by: str | None = None) -> list[dict[str, Any]]:
    if not refs:
        return []
    with db.get_pool().connection() as conn:
        out: list[dict[str, Any]] = []
        for repo, issue_number in dict.fromkeys(refs):
            out.extend(enqueue_refresh(conn, repo, issue_number, reason=reason, source=source, requested_by=requested_by))
        conn.commit()
    return out


def list_refresh_queue(sprint_number: int, state: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    with db.get_pool().connection() as conn:
        where = ["sprint_number = %s"]
        params: list[Any] = [sprint_number]
        if state:
            where.append("state = %s")
            params.append(state)
        params.append(limit)
        rows = conn.execute(
            f"SELECT * FROM sprint_refresh_queue WHERE {' AND '.join(where)} ORDER BY requested_at DESC, id DESC LIMIT %s",
            tuple(params),
        ).fetchall()
        return [dict(r) for r in rows]


def mark_refresh(ref_id: int, *, state: str, error: str | None = None) -> dict[str, Any] | None:
    with db.get_pool().connection() as conn:
        row = conn.execute(
            """UPDATE sprint_refresh_queue
               SET state = %s,
                   attempts = attempts + CASE WHEN %s = 'running' THEN 0 ELSE 1 END,
                   last_attempt_at = CASE WHEN %s = 'running' THEN now() ELSE last_attempt_at END,
                   last_error = %s,
                   refreshed_at = CASE WHEN %s = 'done' THEN now() ELSE refreshed_at END
               WHERE id = %s
               RETURNING *""",
            (state, state, state, error, state, ref_id),
        ).fetchone()
        conn.commit()
        return dict(row) if row else None

def create_or_update_sprint(body: SprintCreate) -> dict[str, Any]:
    with db.get_pool().connection() as conn:
        row = conn.execute(
            """INSERT INTO sprints (sprint_number, title, start_date, end_date, status, capacity_days, goals, metadata, updated_at)
               VALUES (%s, %s, %s::timestamptz, %s::timestamptz, %s, %s, %s, %s, now())
               ON CONFLICT (sprint_number) DO UPDATE
               SET title = EXCLUDED.title,
                   start_date = COALESCE(EXCLUDED.start_date, sprints.start_date),
                   end_date = COALESCE(EXCLUDED.end_date, sprints.end_date),
                   status = EXCLUDED.status,
                   capacity_days = COALESCE(EXCLUDED.capacity_days, sprints.capacity_days),
                   goals = CASE WHEN EXCLUDED.goals <> '[]'::jsonb THEN EXCLUDED.goals ELSE sprints.goals END,
                   metadata = sprints.metadata || EXCLUDED.metadata,
                   updated_at = now()
               RETURNING *""",
            (
                body.sprint_number,
                body.title,
                body.start_date,
                body.end_date,
                body.status,
                body.capacity_days,
                json.dumps(body.goals),
                json.dumps(body.metadata),
            ),
        ).fetchone()
        conn.commit()
    return dict(row)


def get_sprint(sprint_number: int) -> dict[str, Any] | None:
    with db.get_pool().connection() as conn:
        row = conn.execute(
            "SELECT * FROM sprints WHERE sprint_number = %s",
            (sprint_number,),
        ).fetchone()
        return dict(row) if row else None


def get_current_sprint() -> dict[str, Any] | None:
    with db.get_pool().connection() as conn:
        row = conn.execute(
            """SELECT * FROM sprints
                WHERE status = 'active'
                ORDER BY sprint_number DESC LIMIT 1"""
        ).fetchone()
        if not row:
            row = conn.execute(
                "SELECT * FROM sprints ORDER BY sprint_number DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None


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
                "INSERT INTO sprints (sprint_number, title) VALUES (%s, %s) ON CONFLICT DO NOTHING",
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
                if payload.get("close", False):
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

        # Incremental trigger: any sprint event is a signal the item may need a GitHub re-read.
        try:
            enqueue_refresh(conn, event.repo, event.issue_number, reason=f"sprint-event:{event.event_type}",
                            source="sprint", requested_by=event.agent_id, sprint_number=sprint_number)
        except Exception:
            log.warning("record_event: sprint refresh enqueue failed", exc_info=True)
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
            # Match either the stored owner or the derived assignee/agent metadata.
            where.append("(owner = %s OR COALESCE(metadata->>'assignee','') = %s OR COALESCE(metadata->>'owner_agent_id','') = %s)")
            params.extend([owner, owner, owner])

        params.append(limit)
        sql = f"SELECT * FROM sprint_items WHERE {' AND '.join(where)} ORDER BY stage, issue_number LIMIT %s"
        rows = conn.execute(sql, tuple(params)).fetchall()
        return [_item_out(dict(r)) for r in rows]


class GithubIssueSnapshot(BaseModel):
    repo: str = Field(min_length=1, max_length=200)
    issue_number: int = Field(ge=1)
    title: str | None = None
    state: str | None = None  # open/closed
    assignees: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    html_url: str | None = None
    closed_at: str | None = None
    merged_prs: list[int] = Field(default_factory=list)
    build_stamp: str | None = None
    result: str | None = None
    evidence_url: str | None = None


class GithubSyncBatch(BaseModel):
    items: list[GithubIssueSnapshot] = Field(default_factory=list)
    source: str = "github-sync"
    actor: str | None = None


def _labels_set(labels: list[str]) -> set[str]:
    return {str(x).strip().lower() for x in labels if str(x).strip()}


def _stage_from_github(snapshot: GithubIssueSnapshot, current_stage: str | None) -> str | None:
    """Project GitHub facts onto a sprint stage, never regressing progress."""
    labels = _labels_set(snapshot.labels)
    current = current_stage or "1d"
    proposed = current
    # Evidence from GitHub/deploy labels/merged PRs.
    if "deployed" in labels:
        proposed = "1a"
    elif "pending-deploy" in labels:
        proposed = "1b" if stage_rank(current) < stage_rank("1b") else current
    if snapshot.merged_prs and stage_rank(proposed) < stage_rank("1b") and stage_rank(current) < stage_rank("1b"):
        proposed = "1b"
    # Closure is authoritative from GitHub state.
    state = (snapshot.state or "").lower()
    if state == "closed" or snapshot.closed_at:
        # A validated closure keeps PASS evidence; otherwise it's closed-without-PASS.
        if snapshot.result == "PASS":
            proposed = "2"
        elif current == "2":
            proposed = "2"
        else:
            proposed = "2b"
    # Never regress.
    if stage_rank(proposed) < stage_rank(current):
        return current
    return proposed


def apply_github_snapshot(conn, sprint_number: int, snapshot: GithubIssueSnapshot, *, source: str, actor: str | None) -> dict[str, Any]:
    repo = canonical_repo(snapshot.repo)
    row = conn.execute(
        """SELECT * FROM sprint_items WHERE sprint_number=%s AND repo=%s AND issue_number=%s FOR UPDATE""",
        (sprint_number, repo, snapshot.issue_number),
    ).fetchone()
    now_ts = datetime.now(timezone.utc)
    labels = list(dict.fromkeys([str(x).strip() for x in snapshot.labels if str(x).strip()]))
    assignees = [a for a in (snapshot.assignees or []) if a]
    primary_assignee = assignees[0] if assignees else None
    merged_prs = [int(p) for p in snapshot.merged_prs if p]
    if not row:
        # Don't create sprint rows from arbitrary refreshes; only refresh issues already tracked.
        return {"issue_number": snapshot.issue_number, "repo": repo, "created": False, "skipped": "not-in-sprint"}

    current = dict(row)
    current_prs = _json_list(current.get("prs"))
    for pr in merged_prs:
        if pr not in current_prs:
            current_prs.append(pr)
    meta = _json_dict(current.get("metadata"))
    meta.update({"github_assignees": assignees, "github_labels": labels, "github_state": snapshot.state,
                 "github_synced_at": now_ts.isoformat(), "github_source": source})
    if primary_assignee:
        meta["assignee"] = primary_assignee
        meta["github_assignee"] = primary_assignee
    if snapshot.html_url:
        meta["github_url"] = snapshot.html_url
    # Preserve explicit PASS evidence/result; GitHub sync may add but not erase it.
    next_result = current.get("latest_result") or snapshot.result
    if current.get("latest_result") == "PASS":
        next_result = "PASS"
    next_stage = _stage_from_github(snapshot, current.get("stage")) or current.get("stage") or "1d"
    # If we already have PASS evidence, a closed issue becomes validated-closed.
    if (snapshot.state or "").lower() == "closed" and next_result == "PASS":
        next_stage = "2"
    next_owner = primary_assignee or current.get("owner")
    next_evidence = current.get("latest_evidence_url") or snapshot.evidence_url
    next_build = current.get("latest_build_stamp") or snapshot.build_stamp
    conn.execute(
        """UPDATE sprint_items
           SET title = COALESCE(%s, title),
               owner = %s,
               stage = %s,
               latest_result = %s,
               latest_build_stamp = %s,
               latest_evidence_url = %s,
               prs = %s,
               metadata = %s,
               last_touched_at = %s,
               updated_at = %s
           WHERE sprint_number=%s AND repo=%s AND issue_number=%s""",
        (snapshot.title, next_owner, next_stage, next_result, next_build, next_evidence,
         json.dumps(current_prs), json.dumps(meta), now_ts, now_ts,
         sprint_number, repo, snapshot.issue_number),
    )
    return {"issue_number": snapshot.issue_number, "repo": repo, "created": False, "stage": next_stage,
            "owner": next_owner, "assignee": primary_assignee}


def github_sync(sprint_number: int, batch: GithubSyncBatch) -> dict[str, Any]:
    results = []
    with db.get_pool().connection() as conn:
        # ensure sprint exists
        row = conn.execute("SELECT 1 FROM sprints WHERE sprint_number=%s", (sprint_number,)).fetchone()
        if not row:
            raise LookupError(f"sprint {sprint_number} not found")
        for snap in batch.items:
            results.append(apply_github_snapshot(conn, sprint_number, snap, source=batch.source, actor=batch.actor))
            # mark queue row done if present
            conn.execute(
                """UPDATE sprint_refresh_queue
                   SET state='done', refreshed_at=now(), last_error=NULL, last_attempt_at=now(), attempts=attempts+1
                   WHERE sprint_number=%s AND repo=%s AND issue_number=%s""",
                (sprint_number, canonical_repo(snap.repo), snap.issue_number),
            )
        conn.commit()
    return {"sprint_number": sprint_number, "updated": len(results), "items": results}


def seed_items(batch: SprintSeedBatch) -> dict[str, Any]:
    with db.get_pool().connection() as conn:
        sprint = conn.execute(
            "SELECT sprint_number FROM sprints WHERE sprint_number = %s",
            (batch.sprint_number,),
        ).fetchone()
        if not sprint:
            conn.execute(
                """INSERT INTO sprints (sprint_number, title, start_date, end_date, capacity_days, goals)
                   VALUES (%s, %s, %s::timestamptz, %s::timestamptz, %s, %s)""",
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
