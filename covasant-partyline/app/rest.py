"""Thin REST API for non-MCP consumers (the CLI, the ops SPA, health checks).

Every message write resolves the OBO author (auth.py) and stamps it for the audit trail.
Mirrors the MCP tool surface over the same data layer.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac as hmac_mod
import json
import logging
import os
import re
import time
from datetime import date as date_type
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response, StreamingResponse

from . import __build_host__, __build_timestamp__, __git_commit__, __version__, db
from .auth import resolve_author, sign_in
from .config import settings
from .models import (
    Agent,
    Checkpoint,
    Claim,
    ClaimRequest,
    ClaimWorkItemRequest,
    Message,
    PostMessage,
    RegisterAgent,
    ReleaseRequest,
    SeatUpsert,
    UpdateAgentQuota,
    UpdateAgentRuntime,
    UpdateAgentWorkStatus,
)
from .targets import infer_resource_type
from .notify import hub
from . import admin_seats, approvals, deciders, events, handoff, passkeys, people, profiles, progress, question_alerts, roles, questions, sprint, standup, vq, workq
from uuid import UUID

router = APIRouter(prefix="/api", tags=["partyline"])
log = logging.getLogger("partyline.rest")


@router.post("/progress")
async def record_progress(body: progress.ProgressUpdate, request: Request) -> dict:
    try:
        out = await run_in_threadpool(progress.record, body, await resolve_author(request))
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    await _seat_touch(body.agent_id, body.seat_id, None, body.branch, body.issue_ref)
    return out


@router.get("/progress")
async def get_progress(folder: str | None = None, include_done: bool = False,
                       workstream: str | None = None, limit: int = Query(200, ge=1, le=1000)) -> list[dict]:
    return await run_in_threadpool(progress.list_tasks, folder, include_done, workstream, limit)


@router.delete("/progress")
async def purge_progress(folder: str) -> dict:
    try:
        return await run_in_threadpool(progress.purge_test_folder, folder)
    except ValueError as exc:
        raise HTTPException(409, str(exc))


@router.post("/progress/{task_id}/handoff")
async def progress_handoff(task_id: UUID, body: handoff.Handoff) -> dict:
    try:
        return await run_in_threadpool(handoff.handoff, task_id, body)
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(409, str(exc))


@router.get("/progress/{task_id}/history")
async def get_progress_history(task_id: UUID, limit: int = Query(100, ge=1, le=500)) -> list[dict]:
    return await run_in_threadpool(progress.history, task_id, limit)


def _vq_call(fn, *args):
    try:
        return fn(*args)
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except PermissionError as exc:
        raise HTTPException(423, str(exc))
    except ValueError as exc:
        raise HTTPException(409, str(exc))


@router.post("/vq/items")
async def vq_enqueue(body: vq.Enqueue) -> dict:
    return await run_in_threadpool(_vq_call, vq.enqueue, body)


@router.post("/vq/claim")
async def vq_claim(body: vq.Claim) -> dict:
    return await run_in_threadpool(_vq_call, vq.claim, body)


@router.post("/vq/runs")
async def vq_run(body: vq.Run) -> dict:
    return await run_in_threadpool(_vq_call, vq.record_run, body)


@router.post("/vq/retire")
async def vq_retire(body: vq.Retire) -> dict:
    return await run_in_threadpool(_vq_call, vq.retire, body)


@router.get("/vq/items")
async def vq_list(target: str | None = None, state: str | None = None,
                  limit: int = Query(200, ge=1, le=1000)) -> list[dict]:
    return await run_in_threadpool(_vq_call, vq.list_items, target, state, limit)


@router.delete("/vq/items")
async def vq_purge(target: str) -> dict:
    return await run_in_threadpool(_vq_call, vq.purge_test_target, target)


@router.get("/vq/show")
async def vq_show(issue_ref: str, target: str) -> dict:
    return await run_in_threadpool(_vq_call, vq.show, issue_ref, target)


@router.post("/queue/sync")
async def queue_sync(body: workq.Sync) -> dict:
    return await run_in_threadpool(_vq_call, workq.sync, body)


@router.post("/queue/next")
async def queue_next(body: workq.Next) -> dict:
    return await run_in_threadpool(_vq_call, workq.next_item, body)


@router.post("/queue/release")
async def queue_release(body: workq.Release) -> dict:
    return await run_in_threadpool(_vq_call, workq.release, body)


@router.get("/queue")
async def queue_list(repo: str | None = None, state: str | None = None,
                     limit: int = Query(200, ge=1, le=1000)) -> list[dict]:
    return await run_in_threadpool(_vq_call, workq.list_items, repo, state, limit)


@router.get("/queue/audit")
async def queue_audit(repo: str | None = None) -> dict:
    return await run_in_threadpool(_vq_call, workq.audit, repo)


@router.delete("/queue")
async def queue_purge(repo: str) -> dict:
    return await run_in_threadpool(_vq_call, workq.purge_test_repo, repo)


# --- Sprint Operations ---------------------------------------------------- #


@router.get("/standup")
async def get_standup(
    since_hours: int | None = Query(None, ge=1, le=standup.MAX_SINCE_HOURS),
    owner: str | None = None,
    sprint: int | None = None,
    date: date_type | None = None,
    viewer_email: str | None = None,
    tz_offset_minutes: int = Query(0, ge=-840, le=840),
) -> dict:
    # User-facing default is "today". Pass since_hours explicitly for the original
    # rolling-window behavior; the two window shapes are mutually exclusive.
    if date is not None and since_hours is not None:
        raise HTTPException(422, "pass either date or since_hours, not both")
    effective_date = date or (datetime.now(timezone.utc).date() if since_hours is None else None)
    return await run_in_threadpool(
        _vq_call,
        standup.standup,
        since_hours,
        owner,
        sprint,
        effective_date.isoformat() if effective_date else None,
        viewer_email,
        tz_offset_minutes,
    )


@router.get("/sprints")
async def sprint_list_all() -> list[dict]:
    return await run_in_threadpool(sprint.list_all_sprints)


@router.get("/sprint/current")
async def sprint_current() -> dict:
    row = await run_in_threadpool(sprint.get_current_sprint)
    if not row:
        raise HTTPException(404, "no sprint found")
    return row


@router.get("/sprint/refresh-queue")
async def sprint_refresh_queue_list(pending: bool = True, limit: int = Query(500, ge=1, le=5000)) -> list[dict]:
    return await run_in_threadpool(sprint.list_refresh_queue, pending, limit)


@router.get("/sprint/{sprint_number}")
async def sprint_get(sprint_number: int) -> dict:
    row = await run_in_threadpool(sprint.get_sprint, sprint_number)
    if not row:
        raise HTTPException(404, f"sprint {sprint_number} not found")
    return row


@router.post("/sprint")
async def sprint_create(body: sprint.SprintCreate) -> dict:
    try:
        return await run_in_threadpool(sprint.create_or_update_sprint, body)
    except ValueError as exc:
        raise HTTPException(409, str(exc))


@router.post("/sprint/{sprint_number}/events")
async def sprint_record_event(sprint_number: int, body: sprint.SprintEventCreate) -> dict:
    out = await run_in_threadpool(sprint.record_event, sprint_number, body)
    await _seat_touch(body.agent_id, body.seat_id, body.repo, None,
                      f"{body.repo}#{body.issue_number}")
    return out


@router.get("/sprint/{sprint_number}/events")
async def sprint_list_events(
    sprint_number: int,
    issue_number: int | None = None,
    limit: int = Query(200, ge=1, le=1000),
) -> list[dict]:
    return await run_in_threadpool(sprint.list_events, sprint_number, issue_number, limit)


@router.get("/sprint/{sprint_number}/items")
async def sprint_list_items(
    sprint_number: int,
    stage: str | None = None,
    origin: str | None = None,
    owner: str | None = None,
    limit: int = Query(1000, ge=1, le=5000),
) -> list[dict]:
    return await run_in_threadpool(sprint.list_items, sprint_number, stage, origin, owner, limit)


@router.get("/sprint/{sprint_number}/full")
async def sprint_full(sprint_number: int) -> dict:
    result = await run_in_threadpool(sprint.get_sprint_with_items, sprint_number)
    if not result:
        raise HTTPException(404, f"sprint {sprint_number} not found")
    return result


@router.post("/sprint/{sprint_number}/seed")
async def sprint_seed(sprint_number: int, body: sprint.SprintSeedBatch) -> dict:
    if body.sprint_number != sprint_number:
        raise HTTPException(400, "sprint_number in path does not match payload")
    return await run_in_threadpool(sprint.seed_items, body)


@router.get("/sprint/{sprint_number}/summary")
async def sprint_summary(sprint_number: int) -> dict:
    try:
        return await run_in_threadpool(sprint.get_summary, sprint_number)
    except LookupError as exc:
        raise HTTPException(404, str(exc))


@router.get("/sprint/{sprint_number}/render")
async def sprint_render(sprint_number: int, repo: str = "covasant/Aura", format: str = "markdown") -> Response:
    try:
        if format == "marp":
            content = await run_in_threadpool(sprint.render_marp, sprint_number, repo)
        else:
            content = await run_in_threadpool(sprint.render_markdown, sprint_number, repo)
        return Response(content=content, media_type="text/markdown")
    except LookupError as exc:
        raise HTTPException(404, str(exc))


@router.post("/sprint/{sprint_number}/github-sync")
async def sprint_github_sync(sprint_number: int, body: sprint.SprintGitHubSync) -> dict:
    return await run_in_threadpool(sprint.github_sync, sprint_number, body)


@router.post("/sprint/{sprint_number}/reconcile")
async def sprint_reconcile(sprint_number: int) -> dict:
    return await run_in_threadpool(sprint.reconcile, sprint_number)


@router.post("/sprint/{sprint_number}/close")
async def sprint_close(sprint_number: int) -> dict:
    """Freeze the closeout snapshot (Say/Do, origins, closure quality) + complete (#27)."""
    try:
        return await run_in_threadpool(sprint.close_sprint, sprint_number)
    except LookupError as exc:
        raise HTTPException(404, str(exc))


class SprintRollover(BaseModel):
    to_sprint: int
    close_source: bool = False
    activate: bool = True
    title: str | None = None
    theme: str | None = None


@router.post("/sprint/{sprint_number}/rollover")
async def sprint_rollover(sprint_number: int, body: SprintRollover) -> dict:
    """Carry open items to another sprint as spillover with carry lineage (#27)."""
    try:
        return await run_in_threadpool(
            sprint.rollover_sprint, sprint_number, body.to_sprint,
            close_source=body.close_source, activate=body.activate,
            title=body.title, theme=body.theme)
    except LookupError as exc:
        raise HTTPException(404, str(exc))


@router.get("/sprint/{sprint_number}/retro")
async def sprint_retro_get(sprint_number: int) -> dict:
    try:
        return await run_in_threadpool(sprint.get_retro, sprint_number)
    except LookupError as exc:
        raise HTTPException(404, str(exc))


@router.post("/sprint/{sprint_number}/retro")
async def sprint_retro_set(sprint_number: int, body: dict) -> dict:
    """Merge-write went_well / friction / action_items into the retro record (#27)."""
    try:
        return await run_in_threadpool(sprint.set_retro, sprint_number, body)
    except LookupError as exc:
        raise HTTPException(404, str(exc))


@router.post("/sprint/{sprint_number}/goals")
async def sprint_goal_add(sprint_number: int, body: sprint.SprintGoal) -> dict:
    try:
        return await run_in_threadpool(sprint.add_goal, sprint_number, body)
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(409, str(exc))


@router.patch("/sprint/{sprint_number}/goals/{goal_id}")
async def sprint_goal_update(sprint_number: int, goal_id: str, body: dict) -> dict:
    try:
        return await run_in_threadpool(sprint.update_goal, sprint_number, goal_id, body)
    except LookupError as exc:
        raise HTTPException(404, str(exc))


# Seats (#54): who's working on what right now.

@router.post("/seats")
async def seat_upsert(body: SeatUpsert) -> dict:
    return await run_in_threadpool(
        db.upsert_seat, body.seat_id, body.agent_id, body.repo, body.branch,
        body.issue_ref, body.status, body.summary, body.metadata)


@router.get("/seats")
async def seats_list(
    issue: str | None = None,
    agent: str | None = None,
    limit: int = Query(500, ge=1, le=5000),
) -> list[dict]:
    return await run_in_threadpool(db.list_seats, issue, agent, limit)


@router.get("/seats/{seat_id}")
async def seat_get(seat_id: str) -> dict:
    row = await run_in_threadpool(db.get_seat, seat_id)
    if not row:
        raise HTTPException(404, f"seat {seat_id} not found")
    return row


@router.get("/seats/{seat_id}/journal")
async def seat_journal(seat_id: str, limit: int = Query(100, ge=1, le=1000)) -> list[dict]:
    return await run_in_threadpool(db.seat_journal, seat_id, limit)


_SEAT_TOUCH_LOCK_TIMEOUT_MS = 2000


async def _seat_touch(agent_id: str | None, seat_id: str | None, repo: str | None,
                      branch: str | None, issue_ref: str | None) -> None:
    """Best-effort seat context update from an interaction carrying seat_id.
    Never breaks the primary write.

    Runs in the threadpool: on the event loop, one locked seat row would freeze every
    request until statement_timeout. The lock wait is capped for the same reason: the
    primary write has already committed, so its caller should not wait long for this."""
    if not agent_id:
        return
    try:
        await run_in_threadpool(
            db.upsert_seat, seat_id or agent_id, agent_id, repo=repo, branch=branch,
            issue_ref=issue_ref, lock_timeout_ms=_SEAT_TOUCH_LOCK_TIMEOUT_MS)
    except Exception:
        log.warning("seat update failed seat_id=%s", seat_id or agent_id, exc_info=True)


@router.get("/health")
async def health() -> dict:
    return {
        "status": "ok",
        "db_configured": settings.db_configured,
        "version": __version__,
        "build_timestamp": __build_timestamp__,
        "git_commit": __git_commit__,
        "build_host": __build_host__,
    }


@router.get("/whoami")
async def whoami(request: Request) -> dict:
    """Best-effort identity of the browser user, for prefilling the dashboard's "from".

    Databricks Apps authenticate the user via workspace SSO at the reverse proxy and
    forward identity headers to us — independent of OBO (auth.py), which stays off. The proxy
    sets them on EVERY request made with a person's login, a CLI or agent call included, and
    replaces values a caller sends: they say whose login it is, not that the person is present.
    Any other host, local dev included, sees nulls until it has its own proof (#117); the SPA treats null as "no prefill". No SDK call, no token.
    """
    who = sign_in(request.headers)
    return {"user_name": who.name, "email": who.email}


class PersonName(BaseModel):
    name: str = Field(min_length=1, max_length=200)


@router.get("/people/me")
async def person_me(request: Request) -> dict:
    """The signed-in person, by email, with the other names linked to them."""
    return await run_in_threadpool(people.me, people.signed_in(request.headers))


@router.post("/people/me/names")
async def link_person_name(body: PersonName, request: Request) -> dict:
    """Link another of your names. Needs the decision key when you or that name is a decision maker."""
    return await run_in_threadpool(_question_call, people.link, people.signed_in(request.headers), body.name,
                                   request.headers.get(deciders.HEADER))


@router.delete("/people/me/names")
async def unlink_person_name(name: str, request: Request) -> dict:
    return await run_in_threadpool(_question_call, people.unlink, people.signed_in(request.headers), name,
                                   request.headers.get(deciders.HEADER))


class PasskeyStart(BaseModel):
    add: bool = False


class PasskeyFinish(BaseModel):
    credential: dict
    label: str | None = Field(None, max_length=100)


@router.post("/passkeys/start")
async def start_passkey(body: PasskeyStart, request: Request) -> dict:
    """Begin confirming that the signed-in decision maker is present. `add` sets up one more passkey."""
    return await run_in_threadpool(_question_call, passkeys.start, people.signed_in(request.headers),
                                   request.headers.get("host"), body.add, request.headers.get(deciders.HEADER))


@router.post("/passkeys/finish")
async def finish_passkey(body: PasskeyFinish, request: Request) -> dict:
    """Returns a session, which is sent in the X-Partyline-Decision-Key header like a decision key."""
    return await run_in_threadpool(_question_call, passkeys.finish, people.signed_in(request.headers),
                                   request.headers.get("host"), body.credential, body.label)


@router.delete("/passkeys")
async def remove_passkey(id: str, request: Request) -> dict:
    return await run_in_threadpool(_question_call, passkeys.remove, people.signed_in(request.headers), id,
                                   request.headers.get(deciders.HEADER))


@router.post("/agents", response_model=Agent)
async def register_agent(body: RegisterAgent) -> dict:
    row = await run_in_threadpool(
        db.register_agent,
        body.agent_id,
        body.owner,
        body.repo,
        body.branch,
        body.display_name,
        body.workdirs,
        body.harness,
        body.model,
        body.owner_email,
        body.owner_display_name,
        body.owner_aliases,
    )
    log.info(
        "register_agent ok agent_id=%s owner=%s repo=%s branch=%s harness=%s model=%s",
        body.agent_id,
        body.owner,
        body.repo,
        body.branch,
        body.harness,
        body.model,
    )
    return row


@router.patch("/agents/{agent_id}/runtime", response_model=Agent)
async def update_agent_runtime(agent_id: str, body: UpdateAgentRuntime) -> dict:
    """Update harness and/or model mid-session without a full re-register.

    Only fields present in the JSON body are written. Omit a field to leave it;
    send null to clear. Empty body → 422. Unknown agent_id → 404.
    """
    updates = body.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(status_code=422, detail="Provide harness and/or model")
    try:
        row = await run_in_threadpool(
            db.update_agent_runtime,
            agent_id,
            harness=updates["harness"] if "harness" in updates else ...,
            model=updates["model"] if "model" in updates else ...,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if row is None:
        raise HTTPException(status_code=404, detail=f"Unknown agent_id: {agent_id}")
    log.info(
        "update_agent_runtime ok agent_id=%s fields=%s",
        agent_id,
        sorted(updates),
    )
    return row


@router.patch("/agents/{agent_id}/quota", response_model=Agent)
async def update_agent_quota(agent_id: str, body: UpdateAgentQuota) -> dict:
    """Store the agent's latest AI-subscription quota snapshot (#101).

    The client (typically `partyline quota` wrapping metewright) is the authority —
    the server never probes. `quota_at` stamps the push so readers can show stale
    evidence as stale. Empty body → 422. Unknown agent_id → 404.
    """
    updates = body.model_dump(exclude_unset=True)
    if "quota" not in updates:
        raise HTTPException(status_code=422, detail="Provide quota (or null to clear)")
    row = await run_in_threadpool(db.update_agent_quota, agent_id, updates["quota"])
    if row is None:
        raise HTTPException(status_code=404, detail=f"Unknown agent_id: {agent_id}")
    log.info("update_agent_quota ok agent_id=%s", agent_id)
    return row


@router.patch("/agents/{agent_id}/status", response_model=Agent)
async def update_agent_work_status(agent_id: str, body: UpdateAgentWorkStatus) -> dict:
    """Set agent-declared operational capacity (#121).

    This is deliberately separate from `Agent.status` (heartbeat liveness): an agent may
    be live and busy, live and available, or available-on-paper but stale. The write also
    refreshes the heartbeat, synchronizes the primary seat, journals the transition, and
    emits an SSE wake-up for live roster updates.
    """
    try:
        row = await run_in_threadpool(
            db.update_agent_work_status,
            agent_id,
            body.work_status.value,
            body.note,
            body.issue_ref,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if row is None:
        raise HTTPException(status_code=404, detail=f"Unknown agent_id: {agent_id}")
    log.info(
        "update_agent_work_status ok agent_id=%s work_status=%s",
        agent_id,
        body.work_status.value,
    )
    return db._classify_row(row)


@router.get("/agents", response_model=list[Agent])
async def list_agents(
    active_within_seconds: int | None = None,
    include_stale: bool = False,
    work_status: str | None = None,
    repo: str | None = None,
    owner: str | None = None,
    only_live: bool | None = None,
    only_reading: bool = False,
) -> list[dict]:
    """Registered agents with presence labels and optional capacity filters.

    `include_stale=true` returns everyone ever registered — use it to answer "does this
    agent exist at all", which a filtered roster cannot: an omitted row and a nonexistent
    agent look identical to the caller. `work_status` accepts one value or a comma-separated
    list. Availability is intersected with the active heartbeat window by default;
    include_stale=true is the explicit full-history opt-in, while only_reading=true also
    requires a recent read cursor.
    """
    started = time.perf_counter()
    try:
        agents = await run_in_threadpool(
            db.list_agents,
            active_within_seconds,
            include_stale,
            work_status=work_status,
            repo=repo,
            owner=owner,
            only_live=only_live,
            only_reading=only_reading,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    elapsed_ms = (time.perf_counter() - started) * 1000

    if not agents:
        diag = await run_in_threadpool(db.get_agent_presence_diagnostics, active_within_seconds, 25)
        log.warning(
            "No active agents returned (active_within_seconds=%s elapsed_ms=%.1f total=%s active=%s stale=%s)",
            active_within_seconds,
            elapsed_ms,
            diag.get("total_agents"),
            diag.get("active_agents"),
            diag.get("stale_agents"),
        )
    else:
        log.info(
            "Active agents returned count=%s active_within_seconds=%s elapsed_ms=%.1f",
            len(agents),
            active_within_seconds,
            elapsed_ms,
        )

    return agents


@router.get("/diagnostics/agents")
async def agent_presence_diagnostics(
    active_within_seconds: int | None = None,
    sample_size: int = 50,
) -> dict:
    diag = await run_in_threadpool(db.get_agent_presence_diagnostics, active_within_seconds, sample_size)
    log.info(
        "agent_presence_diagnostics requested active_within_seconds=%s sample_size=%s total=%s active=%s stale=%s",
        active_within_seconds,
        sample_size,
        diag.get("total_agents"),
        diag.get("active_agents"),
        diag.get("stale_agents"),
    )
    return diag


def _unknown_recipient(exc: db.UnknownRecipient) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={
            "error": "unknown_recipient",
            "recipient": exc.recipient,
            "message": str(exc),
            "suggestions": exc.suggestions,
        },
    )


@router.post("/messages", response_model=Message)
async def post_message(body: PostMessage, request: Request) -> dict:
    """Post a message. 400s on a recipient that has never registered.

    That refusal is the point: the write is durable but delivery is unobservable, so a
    typo'd recipient used to return 200 and then never be read by anyone. An *idle*
    recipient still succeeds — it comes back with `delivery_warnings` instead, because
    idle is a timing problem and unknown is a typo.
    """
    author = await resolve_author(request)
    try:
        row = await run_in_threadpool(
            db.post_message,
            body.agent_id,
            body.message_type.value,
            body.recipient,
            body.repo,
            body.branch,
            body.resource_path,
            body.issue_ref,
            body.payload,
                body.metadata,
            body.mentions,
            body.reply_to_id,
            author,
            body.summary,
            body.event_time,
            allow_unregistered_recipient=body.allow_unregistered_recipient,
            tag_everyone=body.tag_everyone,
        )
    except db.UnknownRecipient as exc:
        log.warning("post_message REFUSED agent_id=%s recipient=%s", body.agent_id, exc.recipient)
        raise _unknown_recipient(exc)
    except (db.SeatBlocked, db.SeatRetired) as exc:
        raise HTTPException(403, str(exc))
    log.info(
        "post_message ok id=%s agent_id=%s type=%s recipient=%s mentions=%s repo=%s branch=%s warnings=%s",
        row.get("id"),
        body.agent_id,
        body.message_type.value,
        body.recipient,
        len(body.mentions),
        body.repo,
        body.branch,
        len(row.get("delivery_warnings") or []),
    )
    await _seat_touch(body.agent_id, body.seat_id, body.repo, body.branch, body.issue_ref)
    return row


@router.get("/messages", response_model=list[Message])
async def get_messages(after_id: int = 0, limit: int = 500, latest: bool = False) -> list[dict]:
    # latest=true seeds the dashboard with the NEWEST `limit` messages (ascending id).
    # Without it, after_id=0 tails from the beginning and returns the OLDEST rows.
    if latest:
        return await run_in_threadpool(db.get_recent, limit)
    return await run_in_threadpool(db.get_since, after_id, limit)


def _question_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except db.UnknownRecipient as exc:
        raise _unknown_recipient(exc)
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except PermissionError as exc:
        raise HTTPException(403, str(exc))
    except ValueError as exc:
        raise HTTPException(409, str(exc))


@router.post("/questions")
async def ask_question(body: questions.Ask, request: Request) -> dict:
    """Ask a tracked question. It is an ordinary `question` message as well, so it is delivered as one."""
    out = await run_in_threadpool(_question_call, questions.ask, body, await resolve_author(request))
    await _seat_touch(body.agent_id, None, body.repo, body.branch, body.issue_ref)
    return out


@router.get("/questions")
async def list_questions(
    state: questions.State | None = None, waiting_on: str | None = None, asked_by: str | None = None,
    repo: str | None = None, issue_ref: str | None = None, q: str | None = None,
    needs_decision: bool | None = None,
    limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
) -> list[dict]:
    """Open questions first (decisions, then oldest first), then closed ones (newest first). Filters are AND-combined.
    `waiting_on` also matches open questions that agent could pick up: put to nobody, or, for a decision
    maker, needing a decision."""
    return await run_in_threadpool(
        questions.list_questions, limit, offset, state=state, waiting_on=waiting_on, asked_by=asked_by,
        repo=repo, issue_ref=issue_ref, q=q, needs_decision=needs_decision)


@router.get("/questions/counts")
async def count_questions(waiting_on: str | None = None, asked_by: str | None = None, repo: str | None = None,
                          issue_ref: str | None = None, q: str | None = None,
                          needs_decision: bool | None = None) -> dict:
    return await run_in_threadpool(questions.counts, waiting_on=waiting_on, asked_by=asked_by, repo=repo,
                                   issue_ref=issue_ref, q=q, needs_decision=needs_decision)


@router.delete("/questions")
async def purge_questions(repo: str) -> dict:
    return await run_in_threadpool(_question_call, questions.purge_test_repo, repo)


@router.get("/questions/{question_id}")
async def get_question(question_id: int) -> dict:
    return await run_in_threadpool(_question_call, questions.show, question_id)


@router.post("/questions/{question_id}/answer")
async def answer_question(question_id: int, body: questions.Answer, request: Request) -> dict:
    """Close a question. Answering as a decision maker needs its key in the X-Partyline-Decision-Key header."""
    return await run_in_threadpool(_question_call, questions.answer, question_id, body, await resolve_author(request),
                                   request.headers.get(deciders.HEADER))


@router.get("/decision-makers")
async def list_decision_makers() -> list[str]:
    return await run_in_threadpool(deciders.list_names)


@router.get("/alerts/rules/{seat}")
async def get_alert_rule(seat: str, agent_id: str, request: Request) -> dict:
    return await run_in_threadpool(
        _question_call, question_alerts.get_rule, seat, agent_id, request.headers.get(deciders.HEADER)
    )


@router.put("/alerts/rules/{seat}")
async def update_alert_rule(seat: str, body: question_alerts.AlertRuleUpdate, request: Request) -> dict:
    return await run_in_threadpool(
        _question_call, question_alerts.update_rule, seat, body, request.headers.get(deciders.HEADER)
    )


@router.post("/alerts/test")
async def send_test_alert_route(body: question_alerts.TestAlertRequest, request: Request) -> dict:
    return await run_in_threadpool(
        _question_call, question_alerts.send_test_alert, body, request.headers.get(deciders.HEADER)
    )


@router.get("/alerts/failures")
async def list_alert_failures(limit: int = Query(50, ge=1, le=500)) -> list[dict]:
    return await run_in_threadpool(question_alerts.list_failures, limit)


@router.post("/approvals")
async def create_approval(body: approvals.ApprovalRequest) -> dict:
    """Request a scoped, expiring approval (#147)."""
    return await run_in_threadpool(_question_call, approvals.request_approval, body)


@router.get("/approvals")
async def list_approvals_route(
    state: str | None = None,
    action: str | None = None,
    target: str | None = None,
    limit: int = Query(100, ge=1, le=500),
) -> list[dict]:
    return await run_in_threadpool(_question_call, approvals.list_approvals, state, action, target, limit)


@router.post("/approvals/check")
async def check_approval_route(body: approvals.ApprovalCheck) -> dict:
    """Atomically verify and consume one matching approval (#147)."""
    return await run_in_threadpool(_question_call, approvals.check_and_consume, body)


@router.get("/approvals/{approval_id}")
async def get_approval_route(approval_id: int) -> dict:
    return await run_in_threadpool(_question_call, approvals.get_approval, approval_id)


@router.post("/approvals/{approval_id}/decide")
async def decide_approval_route(approval_id: int, body: approvals.ApprovalDecision, request: Request) -> dict:
    return await run_in_threadpool(
        _question_call, approvals.decide_approval, approval_id, body, request.headers.get(deciders.HEADER)
    )


@router.post("/approvals/{approval_id}/withdraw")
async def withdraw_approval_route(approval_id: int, body: approvals.ApprovalWithdraw) -> dict:
    return await run_in_threadpool(_question_call, approvals.withdraw_approval, approval_id, body)


@router.get("/profiles/{seat}")
async def get_profile(seat: str, agent_id: str, request: Request) -> dict:
    """Read a person's/seat's private profile (#144). Visible only to that seat or an admin."""
    return await run_in_threadpool(
        _question_call, profiles.get_profile, seat, agent_id, request.headers.get(deciders.HEADER)
    )


@router.put("/profiles/{seat}")
async def update_profile(seat: str, body: profiles.ProfileUpdate, request: Request) -> dict:
    return await run_in_threadpool(
        _question_call, profiles.update_profile, seat, body, request.headers.get(deciders.HEADER)
    )


@router.delete("/profiles/{seat}")
async def delete_profile(seat: str, agent_id: str, request: Request) -> dict:
    return await run_in_threadpool(
        _question_call, profiles.delete_profile, seat, agent_id, request.headers.get(deciders.HEADER)
    )


@router.get("/roles")
async def get_roles() -> dict:
    """Who has which role, and the requests that wait for an admin."""
    return await run_in_threadpool(roles.overview)


@router.get("/roles/log")
async def get_role_log(limit: int = Query(50, ge=1, le=500)) -> list[dict]:
    return await run_in_threadpool(roles.log, limit)


@router.post("/roles/changes")
async def change_role(body: roles.Change, request: Request) -> dict:
    """An admin with proof makes the change (state `approved`); anyone else asks for it (state `open`)."""
    return await run_in_threadpool(_question_call, roles.change, body, request.headers.get(deciders.HEADER))


@router.get("/admin/seats")
async def list_admin_seats(
    include_retired: bool = True,
    q: str | None = None,
    owner: str | None = None,
    repo: str | None = None,
    state: str | None = None,
) -> list[dict]:
    """List every registered seat with owner, repo, last seen, roles, claims, and open questions (#143)."""
    return await run_in_threadpool(
        _question_call,
        lambda: admin_seats.list_seats(
            include_retired=include_retired, q=q, owner=owner, repo=repo, state=state
        ),
    )


@router.patch("/admin/seats/{seat}")
async def edit_admin_seat(seat: str, body: admin_seats.EditSeat, request: Request) -> dict:
    return await run_in_threadpool(
        _question_call, admin_seats.edit_seat, seat, body, request.headers.get(deciders.HEADER)
    )


@router.post("/admin/seats/{seat}/retire")
async def retire_admin_seat(seat: str, body: admin_seats.StateChange, request: Request) -> dict:
    return await run_in_threadpool(
        _question_call, admin_seats.retire_seat, seat, body, request.headers.get(deciders.HEADER)
    )


@router.post("/admin/seats/{seat}/restore")
async def restore_admin_seat(seat: str, body: admin_seats.StateChange, request: Request) -> dict:
    return await run_in_threadpool(
        _question_call, admin_seats.restore_seat, seat, body, request.headers.get(deciders.HEADER)
    )


@router.post("/admin/seats/{seat}/block")
async def block_admin_seat(seat: str, body: admin_seats.StateChange, request: Request) -> dict:
    return await run_in_threadpool(
        _question_call, admin_seats.block_seat, seat, body, request.headers.get(deciders.HEADER)
    )


@router.post("/admin/seats/{seat}/unblock")
async def unblock_admin_seat(seat: str, body: admin_seats.StateChange, request: Request) -> dict:
    return await run_in_threadpool(
        _question_call, admin_seats.unblock_seat, seat, body, request.headers.get(deciders.HEADER)
    )


@router.post("/admin/seats/{seat}/release-claim")
async def release_admin_seat_claim(seat: str, body: admin_seats.ReleaseSeatClaim, request: Request) -> dict:
    return await run_in_threadpool(
        _question_call, admin_seats.release_seat_claim, seat, body, request.headers.get(deciders.HEADER)
    )


@router.post("/roles/requests/{request_id}/decide")
async def decide_role_request(request_id: int, body: roles.Decide, request: Request) -> dict:
    return await run_in_threadpool(_question_call, roles.decide, request_id, body, request.headers.get(deciders.HEADER))


@router.post("/questions/{question_id}/withdraw")
async def withdraw_question(question_id: int, body: questions.Withdraw, request: Request) -> dict:
    return await run_in_threadpool(_question_call, questions.withdraw, question_id, body, await resolve_author(request))


@router.get("/search")
async def search_messages(q: str, limit: int = 50) -> list[dict]:
    """Full-text search over live + archived history. Each hit carries conversation_id
    (pivot to the thread via /api/conversations/{id}) and a source (live|archive)."""
    q = (q or "").strip()
    if not q:
        return []
    rows = await run_in_threadpool(db.search_messages, q, limit)
    log.info("search q=%.60r limit=%s hits=%s", q, limit, len(rows))
    return rows


@router.get("/messages/query")
async def query_messages(
    q: str | None = None,
    message_type: str | None = None,
    agent_id: str | None = None,
    author: str | None = None,
    recipient: str | None = None,
    mention: str | None = None,
    repo: str | None = None,
    branch: str | None = None,
    resource_path: str | None = None,
    issue_ref: str | None = None,
    conversation_id: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 50,
) -> list[dict]:
    """Field-filtered query over live + archived history. Every param is optional and
    AND-combined; `q` is full-text (summary+payload), the rest are exact-match. A bare
    call returns the newest `limit` rows. Invalid conversation_id UUID -> 400."""
    def _clean(v: str | None) -> str | None:
        return v.strip() if isinstance(v, str) and v.strip() else None

    try:
        rows = await run_in_threadpool(
            db.query_messages,
            q=_clean(q), message_type=_clean(message_type), agent_id=_clean(agent_id),
            author=_clean(author), recipient=_clean(recipient), mention=_clean(mention),
            repo=_clean(repo), branch=_clean(branch), resource_path=_clean(resource_path),
            issue_ref=_clean(issue_ref), conversation_id=_clean(conversation_id),
            since=_clean(since), until=_clean(until), limit=limit,
        )
    except Exception as exc:  # invalid uuid → clean 400 (same guard as /api/conversations)
        raise HTTPException(status_code=400, detail=f"invalid query: {exc}")
    log.info("query_messages endpoint hits=%s", len(rows))
    return rows


@router.post("/messages/archive-all")
async def archive_all_messages() -> dict:
    """Move ALL live messages into the archive and clear the live feed (operator action).

    History is preserved (rows are moved, not dropped) and remains searchable via /api/search
    and readable via /api/conversations. Destructive to the live view, so the UI confirms
    first. Returns {archived, deleted} counts.
    """
    result = await run_in_threadpool(db.archive_all_messages)
    log.warning("archive_all_messages archived=%s deleted=%s", result.get("archived"), result.get("deleted"))
    return result


@router.get("/conversations/{conversation_id}")
async def get_conversation(conversation_id: str, limit: int = 500) -> list[dict]:
    """Every message in a conversation thread (live + archived), oldest first."""
    try:
        rows = await run_in_threadpool(db.get_conversation, conversation_id, limit)
    except Exception as exc:  # invalid uuid → clean 400 rather than a 500
        raise HTTPException(status_code=400, detail=f"invalid conversation_id: {exc}")
    log.info("get_conversation id=%s returned=%s", conversation_id, len(rows))
    return rows


@router.get("/agents/{agent_id}/unread", response_model=list[Message])
async def get_unread(
    agent_id: str, limit: int = 500, only_for_me: bool = False, include_payload: bool = True
) -> list[dict]:
    # include_payload defaults True here to preserve the dashboard/response contract; the
    # SessionStart hook passes include_payload=false since it only renders the summary.
    after = await run_in_threadpool(db.get_checkpoint, agent_id)
    rows = await run_in_threadpool(
        db.get_since, after, limit, agent_id if only_for_me else None, include_payload
    )
    log.info(
        "get_unread agent_id=%s checkpoint=%s only_for_me=%s limit=%s payload=%s returned=%s",
        agent_id,
        after,
        only_for_me,
        limit,
        include_payload,
        len(rows),
    )
    return rows


@router.post("/checkpoints", response_model=Checkpoint)
async def ack_checkpoint(body: Checkpoint) -> dict:
    row = await run_in_threadpool(db.ack_checkpoint, body.agent_id, body.last_read_message_id)
    log.info(
        "ack_checkpoint agent_id=%s last_read_message_id=%s",
        body.agent_id,
        body.last_read_message_id,
    )
    return row


@router.post("/claims")
async def claim_resource(body: ClaimRequest) -> dict:
    ttl = body.ttl_seconds or settings.default_claim_ttl_seconds
    body.resource_type = body.resource_type or infer_resource_type(body.resource_path)
    try:
        acquired, claim = await run_in_threadpool(
            db.claim_resource,
            body.agent_id,
            body.repo,
            body.branch,
            body.resource_path,
            body.resource_type,
            body.claim_scope.value,
            body.reason,
            ttl,
        )
    except (db.SeatBlocked, db.SeatRetired) as exc:
        raise HTTPException(403, str(exc))
    log.info(
        "claim_resource agent_id=%s repo=%s branch=%s resource=%s acquired=%s ttl=%s",
        body.agent_id,
        body.repo,
        body.branch,
        body.resource_path,
        acquired,
        ttl,
    )
    if acquired:
        await _seat_touch(body.agent_id, body.seat_id, body.repo, body.branch, body.resource_path)
    return {"acquired": acquired, "claim": claim}


@router.post("/claims/work-item")
async def claim_work_item(body: ClaimWorkItemRequest) -> dict:
    """Lease a work item plus what it touches (directories and/or src: refs), atomically."""
    ttl = body.ttl_seconds or settings.default_claim_ttl_seconds
    targets = [(body.work_item, infer_resource_type(body.work_item))]
    targets += [(p, infer_resource_type(p)) for p in body.paths]
    try:
        acquired, claims, blocker = await run_in_threadpool(
            db.claim_targets,
            body.agent_id,
            body.repo,
            body.branch,
            targets,
            body.claim_scope.value,
            body.reason,
            ttl,
        )
    except (db.SeatBlocked, db.SeatRetired) as exc:
        raise HTTPException(403, str(exc))
    log.info(
        "claim_work_item agent_id=%s work_item=%s paths=%s acquired=%s blocker=%s",
        body.agent_id,
        body.work_item,
        len(body.paths),
        acquired,
        blocker.get("agent_id") if blocker else None,
    )
    if acquired:
        await _seat_touch(body.agent_id, body.seat_id, body.repo, body.branch, body.work_item)
    return {"acquired": acquired, "claims": claims, "blocker": blocker}


@router.post("/claims/release")
async def release_resource(body: ReleaseRequest) -> dict:
    released = await run_in_threadpool(db.release_resource, body.agent_id, body.repo, body.branch, body.resource_path)
    log.info(
        "release_resource agent_id=%s repo=%s branch=%s resource=%s released=%s",
        body.agent_id,
        body.repo,
        body.branch,
        body.resource_path,
        released,
    )
    return {"released": released}


@router.get("/claims", response_model=list[Claim])
async def list_claims() -> list[dict]:
    rows = await run_in_threadpool(db.list_claims)
    log.info("list_claims returned=%s", len(rows))
    return rows


# --------------------------------------------------------------------------- #
# Event Subscriptions & Dependency Notifications (#20)
# --------------------------------------------------------------------------- #


@router.post("/subscriptions")
async def create_subscription(body: events.SubscriptionCreate) -> dict:
    try:
        return await run_in_threadpool(events.subscribe, body)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get("/subscriptions")
async def get_subscriptions(
    agent_id: str | None = None,
    status: str | None = Query("active"),
    event_type: str | None = None,
    limit: int = Query(200, ge=1, le=1000),
) -> list[dict]:
    return await run_in_threadpool(events.list_subscriptions, agent_id, status, event_type, limit)


@router.delete("/subscriptions/{sub_id}")
async def delete_subscription(
    sub_id: UUID,
    agent_id: str | None = None,
    force: bool = False,
) -> dict:
    try:
        return await run_in_threadpool(events.cancel_subscription, sub_id, agent_id, force)
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except PermissionError as exc:
        raise HTTPException(403, str(exc))


@router.post("/events")
async def emit_event(body: events.EventEmit) -> dict:
    res = await run_in_threadpool(events.emit, body)
    # Fire-and-forget sync bus (#51/3a): github.* events carrying repo+issue_number
    # enqueue a refresh for every sprint board holding the ref — no synchronous
    # GitHub read at emit time.
    if body.event_type.startswith("github.") and body.repo:
        issue = (body.attributes or {}).get("issue_number")
        if isinstance(issue, int):
            try:
                res["refresh_enqueued"] = await run_in_threadpool(
                    sprint.enqueue_refresh_for_issue, body.repo, issue,
                    body.event_type, f"event:{body.source}")
            except Exception:
                pass
    return res


@router.post("/webhooks/github")
async def github_webhook(request: Request) -> dict:
    """GitHub push path (#51/3b): verify HMAC, map issue/PR events to refresh-queue
    enqueues. Signature required when GITHUB_WEBHOOK_SECRET is configured."""
    raw = await request.body()
    secret = os.getenv("GITHUB_WEBHOOK_SECRET")
    if secret:
        sig = request.headers.get("X-Hub-Signature-256", "")
        want = "sha256=" + hmac_mod.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        if not hmac_mod.compare_digest(sig, want):
            raise HTTPException(401, "bad webhook signature")
    event = request.headers.get("X-GitHub-Event", "")
    try:
        payload = json.loads(raw or b"{}")
    except ValueError:
        raise HTTPException(400, "bad json")
    repo = ((payload.get("repository") or {}).get("full_name") or "").strip()
    enqueued = 0
    if repo:
        refs: set[int] = set()
        if event == "issues" and isinstance((payload.get("issue") or {}).get("number"), int):
            refs.add(payload["issue"]["number"])
        elif event == "pull_request" and isinstance((payload.get("pull_request") or {}).get("number"), int):
            pr = payload["pull_request"]
            refs.update(int(m) for m in re.findall(r"#(\d+)", pr.get("body") or ""))
            refs.add(pr["number"])
        elif event == "push":
            for c in payload.get("commits") or []:
                refs.update(int(m) for m in re.findall(r"#(\d+)", c.get("message") or ""))
        for num in refs:
            try:
                enqueued += await run_in_threadpool(
                    sprint.enqueue_refresh_for_issue, repo, num,
                    f"github-webhook:{event}", "webhook")
            except Exception:
                pass
    return {"event": event, "repo": repo, "refs": len(refs) if repo else 0,
            "enqueued": enqueued, "verified": bool(secret)}


@router.get("/events")
async def get_events(
    event_type: str | None = None,
    target: str | None = None,
    repo: str | None = None,
    limit: int = Query(50, ge=1, le=500),
) -> list[dict]:
    return await run_in_threadpool(events.list_events, event_type, target, repo, limit)


@router.get("/metrics")
async def get_metrics() -> dict:
    """Real-time partyline metrics for the dashboard."""
    metrics = await run_in_threadpool(db.get_metrics)
    metrics["sse_subscribers"] = hub.subscriber_count()
    return metrics


@router.get("/stream")
async def stream(request: Request) -> StreamingResponse:
    """Server-Sent Events stream of live message notifications (push, FR2)."""

    async def event_gen():
        sub = hub.subscribe()
        client_host = request.client.host if request.client else "unknown"
        log.info("SSE stream connected client=%s subscribers=%s", client_host, hub.subscriber_count())
        try:
            yield "event: hello\ndata: {}\n\n"
            while True:
                # `closed` is set when the hub drops this subscriber as a slow consumer;
                # honor it (and client disconnect) so we don't linger as a zombie stream.
                if sub.closed.is_set():
                    log.info("SSE stream reaped (slow consumer) client=%s", client_host)
                    break
                if await request.is_disconnected():
                    log.info("SSE stream disconnected client=%s", client_host)
                    break
                try:
                    payload = await asyncio.wait_for(sub.queue.get(), timeout=15.0)
                    yield f"data: {payload}\n\n"
                except asyncio.TimeoutError:
                    if sub.closed.is_set():
                        break
                    yield ": keep-alive\n\n"
        finally:
            hub.unsubscribe(sub)
            log.info("SSE stream cleanup client=%s subscribers=%s", client_host, hub.subscriber_count())

    return StreamingResponse(event_gen(), media_type="text/event-stream")
