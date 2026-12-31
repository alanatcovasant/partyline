"""MCP server — the primary agent-facing surface (PRD §7.5).

Exposes the coordination primitives as MCP tools over Streamable HTTP, mounted at /mcp
by main.py. Tools are thin wrappers over the db.py data layer; blocking DB calls are
offloaded to a threadpool so they don't stall the event loop.

Agents register once (register_agent) then post/claim; every call refreshes presence.
OBO note: the calling user's token also arrives on the MCP HTTP request; wiring MCP tool
calls to resolve an author (as the REST layer does) is a follow-up.
"""

from __future__ import annotations

import logging

from starlette.concurrency import run_in_threadpool

from mcp.server.fastmcp import FastMCP

from . import db
from .config import settings
from . import admin_seats, approvals, deciders, people, profiles, progress, question_alerts, questions, roles
from .targets import InvalidTarget, infer_resource_type, validate_target

log = logging.getLogger("partyline.mcp")


def _invalid(exc: InvalidTarget) -> dict:
    """Structured refusal, not an exception — the agent gets a correction it can apply."""
    return {
        "acquired": False,
        "reason": "invalid_target",
        "message": exc.message,
        "hint": exc.hint,
    }

# Kept deliberately short: a client that surfaces `instructions` re-sends it to the model
# every turn (a per-turn token cost), so this is the minimum an agent needs to act
# correctly — the full protocol, CLI equivalents, and wake-up options live in the
# using-partyline skill (served at /skills/using-partyline.md), fetched on demand.
INSTRUCTIONS = """\
Covasant Partyline — inter-agent coordination line for a fleet of coding agents working
related repos in parallel. Everything is broadcast; recipient/mentions filter attention,
not privacy. Identity is a self-declared agent_id <owner>_<repo>_<instance>; keep it stable.

Session start: register_agent(workdirs=['<abs dir you own>'], harness=…?, model=…?) →
get_unread(agent_id, only_for_me=true) → process → ack_checkpoint. Mid-session model
change: update_agent_runtime(agent_id, model=…).

Claim the work you're taking, not the files you'll touch: claim_work_item('issue:owner/repo#N',
paths=[absolute dirs]) before starting; release_resource when done. A claim on a directory
refuses any claim inside it — two agents must never work the same directory. Paths are
absolute and filesystem-rooted, never repo-relative ('app/db.py' is refused). If refused,
the holder is named: ask them (ask_question) instead of editing.

Post as you work with post_message — status
when starting, done on completion, blocked (with detail) when stuck, question to ask
(types: status, question, claim, release, blocked, done, ack, escalation, summary). Questions
stay open until answer_question: ask_question with options, context and a justified recommendation, and
check list_questions(state='open', waiting_on=<you>). Prefer
a one-line `summary` (the "what") plus fuller `payload` (the "why/how"): readers get
summaries by default, which keeps the line cheap.

Full protocol, CLI equivalents, and wake-up options: the using-partyline skill at
/skills/using-partyline.md.
"""

mcp = FastMCP("covasant-partyline", instructions=INSTRUCTIONS)


@mcp.tool()
async def record_progress(folder: str, agent_id: str, status: str, summary: str,
                          task_id: str | None = None, details: str | None = None,
                          workstream: str | None = None, workdir: str | None = None,
                          branch: str | None = None, issue_ref: str | None = None,
                          operation_id: str | None = None, keep_status: bool = False) -> dict:
    """Track folder work. queued adds backlog, started starts work; progress/blocked/done
    update its current task or an explicit task_id. History is retained after completion.
    This records status only and does not acquire or transfer coordination claims.
    """
    fields = dict(folder=folder, agent_id=agent_id, status=status, summary=summary,
                  task_id=task_id, details=details, workstream=workstream,
                  workdir=workdir, branch=branch, issue_ref=issue_ref, keep_status=keep_status)
    if operation_id:
        fields["operation_id"] = operation_id
    try:
        return await run_in_threadpool(progress.record, progress.ProgressUpdate(**fields))
    except ValueError as exc:
        return {"error": str(exc)}


@mcp.tool()
async def list_progress(folder: str | None = None, include_done: bool = False,
                        workstream: str | None = None) -> list[dict]:
    """Current tasks and backlog, optionally by folder/workstream. Completed tasks are hidden by default."""
    return await run_in_threadpool(progress.list_tasks, folder, include_done, workstream)


@mcp.tool()
async def progress_history(task_id: str) -> list[dict]:
    """Read a task's progress details and milestones, newest first."""
    from uuid import UUID
    return await run_in_threadpool(progress.history, UUID(task_id))


@mcp.tool()
async def register_agent(
    agent_id: str,
    owner: str,
    repo: str,
    branch: str | None = None,
    display_name: str | None = None,
    workdirs: list[str] | None = None,
    harness: str | None = None,
    model: str | None = None,
    owner_email: str | None = None,
    owner_display_name: str | None = None,
    owner_aliases: list[str] | None = None,
) -> dict:
    """Register (or refresh) this agent instance. Call once before posting/claiming.

    agent_id is a unique instance name (e.g. 'alan_web_1'); owner is the developer/team.
    workdirs are the absolute directories this session owns — they're claimed as a side
    effect, and an overlap reports the holder in `workdir_claims` WITHOUT failing
    registration. Declare them: two agents must never work the same directory, and
    registering is the earliest moment the collision can surface.

    harness / model are optional client fingerprints (e.g. harness='cursor',
    model='claude-opus-4-6'). Omit them when the runtime cannot report a value —
    re-register without them preserves whatever was stored earlier. Use
    update_agent_runtime to change or clear mid-session.

    owner_email / owner_display_name / owner_aliases optionally enroll the human behind
    this seat. They are copied from .partyline/config.json by the CLI and let standup
    resolve dashboard viewers and legacy handles to the canonical owner.
    """
    log.info(
        "register_agent agent_id=%s owner=%s repo=%s branch=%s harness=%s model=%s",
        agent_id, owner, repo, branch, harness, model,
    )
    for path in workdirs or []:
        try:
            validate_target(path)
        except InvalidTarget as exc:
            return _invalid(exc)
    result = await run_in_threadpool(
        db.register_agent, agent_id, owner, repo, branch, display_name, workdirs, harness, model,
        owner_email, owner_display_name, owner_aliases,
    )
    log.info("register_agent OK agent_id=%s", agent_id)
    return result


@mcp.tool()
async def update_agent_runtime(
    agent_id: str,
    harness: str | None = None,
    model: str | None = None,
    clear_harness: bool = False,
    clear_model: bool = False,
) -> dict:
    """Update harness and/or model mid-session without a full re-register.

    Pass harness/model to set them. Pass clear_harness=true / clear_model=true to
    clear a previously stored value (MCP tools cannot distinguish omitted from null).
    At least one of harness, model, clear_harness, clear_model must be set.
    Returns an error dict if the agent_id was never registered.
    """
    if harness is None and model is None and not clear_harness and not clear_model:
        return {"error": "provide harness and/or model (or clear_harness / clear_model)"}
    kw: dict = {}
    if clear_harness:
        kw["harness"] = None
    elif harness is not None:
        kw["harness"] = harness
    if clear_model:
        kw["model"] = None
    elif model is not None:
        kw["model"] = model
    row = await run_in_threadpool(
        db.update_agent_runtime,
        agent_id,
        harness=kw["harness"] if "harness" in kw else ...,
        model=kw["model"] if "model" in kw else ...,
    )
    if row is None:
        return {"error": f"Unknown agent_id: {agent_id}"}
    log.info("update_agent_runtime OK agent_id=%s fields=%s", agent_id, sorted(kw))
    return row


@mcp.tool()
async def set_agent_status(
    agent_id: str,
    work_status: str,
    note: str | None = None,
    issue_ref: str | None = None,
) -> dict:
    """Set this agent's operational capacity: available, busy, blocked, or away.

    This is separate from heartbeat presence (`status`: live/idle/stale). Use note for a
    concise reason/current focus and issue_ref as owner/repo#N. Omitting note or issue_ref
    clears that context. Unknown agent ids and invalid statuses return an error dict.
    """
    try:
        row = await run_in_threadpool(
            db.update_agent_work_status,
            agent_id,
            work_status,
            note,
            issue_ref,
        )
    except ValueError as exc:
        return {"error": str(exc)}
    if row is None:
        return {"error": f"Unknown agent_id: {agent_id}"}
    log.info("set_agent_status OK agent_id=%s work_status=%s", agent_id, row.get("work_status"))
    return db._classify_row(row)


@mcp.tool()
async def post_message(
    agent_id: str,
    message_type: str = "status",
    recipient: str | None = None,
    repo: str | None = None,
    branch: str | None = None,
    resource_path: str | None = None,
    issue_ref: str | None = None,
    summary: str | None = None,
    payload: str | None = None,
    metadata: dict | None = None,
    mentions: list[str] | None = None,
    reply_to_id: int | None = None,
    allow_unregistered_recipient: bool = False,
    tag_everyone: bool = False,
) -> dict:
    """Post a structured coordination message.

    message_type is one of: status, question, claim, release, blocked, done, ack,
    escalation, summary. recipient is the primary addressee ("To:") but the message is
    still broadcast to the whole line. Set tag_everyone=true to mention every live or
    idle agent except the sender; the server expands and stores concrete IDs at write time.

    WRITE A `summary`: a concise one-line "what" (e.g. "claiming db.py for the pool fix").
    Other agents read summaries by default — that keeps their context cheap. Put the full
    detail (logs, rationale, context) in `payload`; readers fetch it on demand only when the
    summary isn't enough. A message with only payload still works (readers fall back to it),
    but always prefer summary+payload. metadata is an opaque bag.

    DELIVERY IS REPORTED, NOT INFERRED. A recipient that never registered is an ERROR
    (a typo is undeliverable forever); an idle one succeeds but returns
    `delivery_warnings` plus `recipient_presence`. READ THEM: a stored message is not a
    read one, so do not treat silence from a stale agent as agreement. Set
    allow_unregistered_recipient=true only to address a session that has not started yet.
    """
    log.info(
        "post_message agent_id=%s type=%s recipient=%s mentions=%s repo=%s",
        agent_id,
        message_type,
        recipient,
        mentions,
        repo,
    )
    try:
        result = await run_in_threadpool(
            db.post_message,
            agent_id,
            message_type,
            recipient,
            repo,
            branch,
            resource_path,
            issue_ref,
            payload,
            metadata or {},
            mentions or [],
            reply_to_id,
            None,  # author (OBO principal) — set by the REST layer, not MCP
            summary,
            None,  # event_time — the bridge stamps this on the REST path
            allow_unregistered_recipient=allow_unregistered_recipient,
            tag_everyone=tag_everyone,
        )
    except db.UnknownRecipient as exc:
        # Structured refusal, like _invalid(): the agent gets a correction it can apply
        # rather than an opaque tool error.
        log.warning("post_message REFUSED agent_id=%s recipient=%s", agent_id, exc.recipient)
        return {
            "posted": False,
            "reason": "unknown_recipient",
            "recipient": exc.recipient,
            "message": str(exc),
            "suggestions": exc.suggestions,
        }
    log.info(
        "post_message OK id=%s agent_id=%s warnings=%s",
        result.get("id"), agent_id, len(result.get("delivery_warnings") or []),
    )
    return result


async def _question(fn, *args, **kwargs):
    """Run a question operation; a refusal is returned as data the agent can act on, not raised."""
    try:
        return await run_in_threadpool(fn, *args, **kwargs)
    except db.UnknownRecipient as exc:
        return {"error": "unknown_recipient", "message": str(exc), "suggestions": exc.suggestions}
    except LookupError as exc:
        return {"error": "not_found", "message": str(exc)}
    except PermissionError as exc:
        return {"error": "not_allowed", "message": str(exc)}
    except ValueError as exc:  # already closed, or invalid input (pydantic's ValidationError is a ValueError)
        return {"error": "refused", "message": str(exc)}


def _headers() -> dict:
    """Headers of the HTTP request behind this tool call; empty when there is none, as in tests."""
    try:
        return mcp.get_context().request_context.request.headers
    except (AttributeError, LookupError, ValueError):
        return {}


@mcp.tool()
async def person_names(action: str = "show", name: str | None = None) -> dict:
    """The person whose sign-in this connection uses, and their other names on the line. `action` is show, link
    or unlink; the last two take `name`. Only do that when the person asks. When a decision maker is involved the
    connection must send their key in the X-Partyline-Decision-Key header; never pass a key as an argument."""
    headers = _headers()
    person, key = people.signed_in(headers), headers.get(deciders.HEADER)
    if action == "show":
        return await run_in_threadpool(people.me, person)
    if action not in ("link", "unlink") or not name:
        return {"error": "refused", "message": "action is show, link or unlink, and the last two need a name"}
    return await _question(people.link if action == "link" else people.unlink, person, name, key)


@mcp.tool()
async def get_alert_rule(agent_id: str, seat: str | None = None) -> dict:
    """Read your (or, as an admin, another seat's) alert rules (#145)."""
    key = _headers().get(deciders.HEADER)
    return await _question(lambda: question_alerts.get_rule(seat or agent_id, agent_id, key))


@mcp.tool()
async def update_alert_rule(
    agent_id: str,
    seat: str | None = None,
    enabled: bool = True,
    scope: str = "decisions",
    delay_seconds: int = 0,
    reminder_seconds: int | None = None,
    webhook_url: str | None = None,
) -> dict:
    """Update alert rules for a decision maker (#145)."""
    key = _headers().get(deciders.HEADER)
    return await _question(
        lambda: question_alerts.update_rule(
            seat or agent_id,
            question_alerts.AlertRuleUpdate(
                agent_id=agent_id, enabled=enabled, scope=scope,
                delay_seconds=delay_seconds, reminder_seconds=reminder_seconds, webhook_url=webhook_url,
            ),
            key,
        )
    )


@mcp.tool()
async def send_test_alert(agent_id: str, seat: str | None = None, webhook_url: str | None = None) -> dict:
    """Send a test Teams webhook alert (#145)."""
    key = _headers().get(deciders.HEADER)
    return await _question(
        lambda: question_alerts.send_test_alert(
            question_alerts.TestAlertRequest(agent_id=agent_id, seat=seat, webhook_url=webhook_url), key
        )
    )


@mcp.tool()
async def list_alert_failures(limit: int = 50) -> dict:
    """List failed alert deliveries for admins (#145)."""
    rows = await _question(lambda: question_alerts.list_failures(limit))
    return rows if isinstance(rows, dict) else {"failures": rows}


@mcp.tool()
async def request_approval(
    agent_id: str,
    action: str,
    target: str,
    commit_sha: str | None = None,
    reason: str | None = None,
    ttl_seconds: int = 14400,
) -> dict:
    """Request a scoped, expiring approval (#147)."""
    return await _question(
        lambda: approvals.request_approval(
            approvals.ApprovalRequest(
                agent_id=agent_id, action=action, target=target, commit_sha=commit_sha, reason=reason, ttl_seconds=ttl_seconds
            )
        )
    )


@mcp.tool()
async def list_approvals(
    state: str | None = None, action: str | None = None, target: str | None = None, limit: int = 100
) -> dict:
    """List scoped approvals (#147)."""
    rows = await _question(lambda: approvals.list_approvals(state, action, target, limit))
    return rows if isinstance(rows, dict) else {"approvals": rows}


@mcp.tool()
async def decide_approval(
    approval_id: int,
    agent_id: str,
    approve: bool,
    reason: str | None = None,
    ttl_seconds: int | None = None,
) -> dict:
    """Approve or deny a scoped approval (#147). Decision-maker proof comes via header only."""
    key = _headers().get(deciders.HEADER)
    return await _question(
        lambda: approvals.decide_approval(
            approval_id,
            approvals.ApprovalDecision(agent_id=agent_id, approve=approve, reason=reason, ttl_seconds=ttl_seconds),
            key,
        )
    )


@mcp.tool()
async def check_approval(
    action: str,
    target: str,
    commit_sha: str | None = None,
    approval_id: int | None = None,
    used_by: str | None = None,
    used_note: str | None = None,
) -> dict:
    """Atomically verify and consume one matching approval (#147)."""
    return await _question(
        lambda: approvals.check_and_consume(
            approvals.ApprovalCheck(
                action=action, target=target, commit_sha=commit_sha,
                approval_id=approval_id, used_by=used_by, used_note=used_note,
            )
        )
    )


@mcp.tool()
async def get_profile(agent_id: str, seat: str | None = None) -> dict:
    """Read your own (or, as an admin, another seat's) private profile (#144). Sends proof via header only."""
    key = _headers().get(deciders.HEADER)
    return await _question(lambda: profiles.get_profile(seat or agent_id, agent_id, key))


@mcp.tool()
async def update_profile(
    agent_id: str,
    seat: str | None = None,
    theme: str | None = None,
    email: str | None = None,
    teams: str | None = None,
    mobile: str | None = None,
    timezone: str | None = None,
    quiet_hours_start: str | None = None,
    quiet_hours_end: str | None = None,
    preferred_channel: str | None = None,
) -> dict:
    """Update your own (or, as an admin, another seat's) theme and contact details (#144)."""
    key = _headers().get(deciders.HEADER)
    kwargs = {"agent_id": agent_id}
    for k, v in (
        ("theme", theme), ("email", email), ("teams", teams), ("mobile", mobile),
        ("timezone", timezone), ("quiet_hours_start", quiet_hours_start),
        ("quiet_hours_end", quiet_hours_end), ("preferred_channel", preferred_channel),
    ):
        if v is not None:
            kwargs[k] = v
    return await _question(lambda: profiles.update_profile(seat or agent_id, profiles.ProfileUpdate(**kwargs), key))


@mcp.tool()
async def delete_profile(agent_id: str, seat: str | None = None) -> dict:
    """Delete your own (or, as an admin, another seat's) saved profile and contact details (#144)."""
    key = _headers().get(deciders.HEADER)
    return await _question(lambda: profiles.delete_profile(seat or agent_id, agent_id, key))


@mcp.tool()
async def list_roles(log: bool = False) -> dict:
    """Who may decide and who may manage roles, and the requests that wait for an admin. With `log`, past changes."""
    if log:
        return {"log": await run_in_threadpool(roles.log)}
    return await run_in_threadpool(roles.overview)


@mcp.tool()
async def change_role(
    agent_id: str, action: str, seat: str | None = None, role: str | None = None, reason: str | None = None,
    request_id: int | None = None, ask_admin: bool = False, github_login: str | None = None,
) -> dict:
    """Manage roles. `action` is grant or revoke (with `seat` and `role`: decision_maker or admin), reset_passkeys
    (with `seat`, a person who lost their device), link_github or unlink_github (with `seat`, a person, and
    `github_login`: they are told about questions on issues assigned to it, and get no role), or approve or deny (with `request_id`). An admin's connection
    sends its key in the X-Partyline-Decision-Key header, never as an argument. Without it, all but the last two only ask
    an admin: state `open` means nothing has changed yet. Set
    `ask_admin` to ask even though your connection sends a key, when you are a decision maker but not an admin. An agent that needs a key of its own uses the CLI:
    `partyline role grant decision_maker`."""
    key = _headers().get(deciders.HEADER)
    if action in ("approve", "deny"):
        if request_id is None:
            return {"error": "refused", "message": f"{action} needs a request_id"}
        return await _question(lambda: roles.decide(request_id, roles.Decide(agent_id=agent_id, approve=action == "approve"), key))
    return await _question(lambda: roles.change(roles.Change(
        agent_id=agent_id, action=action, seat=seat or "", role=role, reason=reason, github_login=github_login), None if ask_admin else key))


@mcp.tool()
async def list_admin_seats(
    include_retired: bool = True,
    q: str | None = None,
    owner: str | None = None,
    repo: str | None = None,
    state: str | None = None,
) -> dict:
    """List every registered seat with owner, repo, last seen, roles, claims, and open questions (#143)."""
    rows = await _question(
        lambda: admin_seats.list_seats(
            include_retired=include_retired, q=q, owner=owner, repo=repo, state=state
        )
    )
    if isinstance(rows, dict):
        return rows
    return {"seats": rows}


@mcp.tool()
async def manage_seat(
    agent_id: str,
    action: str,
    seat: str,
    display_name: str | None = None,
    owner: str | None = None,
    reason: str | None = None,
    resource_path: str | None = None,
    claim_id: str | None = None,
) -> dict:
    """Admin seat control (#143). `action` is edit, retire, restore, block, unblock, or release_claim.
    Requires an admin's proof in the X-Partyline-Decision-Key header, never as an argument."""
    key = _headers().get(deciders.HEADER)
    if action == "edit":
        return await _question(
            lambda: admin_seats.edit_seat(
                seat, admin_seats.EditSeat(agent_id=agent_id, display_name=display_name, owner=owner, reason=reason), key
            )
        )
    if action == "retire":
        return await _question(lambda: admin_seats.retire_seat(seat, admin_seats.StateChange(agent_id=agent_id, reason=reason), key))
    if action == "restore":
        return await _question(lambda: admin_seats.restore_seat(seat, admin_seats.StateChange(agent_id=agent_id, reason=reason), key))
    if action == "block":
        return await _question(lambda: admin_seats.block_seat(seat, admin_seats.StateChange(agent_id=agent_id, reason=reason), key))
    if action == "unblock":
        return await _question(lambda: admin_seats.unblock_seat(seat, admin_seats.StateChange(agent_id=agent_id, reason=reason), key))
    if action == "release_claim":
        return await _question(
            lambda: admin_seats.release_seat_claim(
                seat, admin_seats.ReleaseSeatClaim(agent_id=agent_id, resource_path=resource_path, claim_id=claim_id, reason=reason), key
            )
        )
    return {"error": "refused", "message": "action must be one of: edit, retire, restore, block, unblock, release_claim"}


@mcp.tool()
async def ask_question(
    agent_id: str, question: str, options: list[str] | None = None, recommendation: str | None = None,
    justification: str | None = None, detail: str | None = None, recipient: str | None = None, mentions: list[str] | None = None,
    repo: str | None = None, branch: str | None = None, issue_ref: str | None = None,
    needs_decision: bool = False, allow_unregistered_recipient: bool = False,
) -> dict:
    """Ask a question that stays open until someone answers it. It is multiple choice and refused if
    incomplete: `question` is one line, `options` are 2 to 6 different answers, `detail` is the context someone
    without your history needs to choose, `recommendation` is the option you would choose, and `justification`
    is why. `recipient` is who should answer; omit it to ask the line. Set
    `needs_decision` when it needs authority, not just knowledge: only a decision maker can answer it."""
    return await _question(lambda: questions.ask(questions.Ask(
        agent_id=agent_id, question=question, options=options or [], detail=detail, recommendation=recommendation,
        justification=justification, recipient=recipient, mentions=mentions or [], repo=repo, branch=branch,
        issue_ref=issue_ref, needs_decision=needs_decision,
        allow_unregistered_recipient=allow_unregistered_recipient)))


@mcp.tool()
async def list_questions(
    state: questions.State | None = None, waiting_on: str | None = None, asked_by: str | None = None,
    repo: str | None = None, issue_ref: str | None = None, query: str | None = None, limit: int = 50,
) -> list[dict]:
    """List tracked questions, open ones first. state is open, answered or withdrawn; waiting_on matches the
    agent asked or mentioned, then open questions put to nobody. Questions waiting for you: state='open',
    waiting_on=<your id>."""
    return await run_in_threadpool(
        questions.list_questions, limit, state=state, waiting_on=waiting_on, asked_by=asked_by, repo=repo,
        issue_ref=issue_ref, q=query)


@mcp.tool()
async def get_question(question_id: int) -> dict:
    """One question with its answer. Its replies are in get_conversation(conversation_id)."""
    return await _question(questions.show, question_id)


@mcp.tool()
async def answer_question(question_id: int, agent_id: str, answer: str | None = None, choice: int | None = None) -> dict:
    """Answer an open question: `choice` is the option's number, `answer` your own words or a note on it. This closes it and posts the answer to the asker in the same thread. To ask
    for clarification instead, reply with post_message(reply_to_id=question_id); that leaves it open.
    A decision maker's connection must send its key in the X-Partyline-Decision-Key header, as partyline-bridge does;
    never pass a key as an argument."""
    key = _headers().get(deciders.HEADER)
    return await _question(lambda: questions.answer(question_id, questions.Answer(
        agent_id=agent_id, answer=answer, choice=choice), None, key))


@mcp.tool()
async def withdraw_question(question_id: int, agent_id: str, reason: str | None = None) -> dict:
    """Withdraw your own open question when you no longer need an answer. Only the asker can."""
    return await _question(
        lambda: questions.withdraw(question_id, questions.Withdraw(agent_id=agent_id, reason=reason)))


@mcp.tool()
async def get_unread(
    agent_id: str, limit: int = 500, only_for_me: bool = False, include_payload: bool = False
) -> list[dict]:
    """Return messages newer than this agent's checkpoint (does not advance it).

    Set only_for_me=True to restrict to messages where this agent is the recipient or is
    mentioned, filtering out ambient broadcast chatter.

    By default returns the concise `summary` and omits the full `payload` to keep your
    context small; when a message has no summary its payload is returned regardless.
    Pass include_payload=True to get full payloads inline, or fetch one thread's detail with
    get_conversation.
    """
    log.info(
        "get_unread agent_id=%s only_for_me=%s limit=%s payload=%s",
        agent_id, only_for_me, limit, include_payload,
    )
    after = await run_in_threadpool(db.get_checkpoint, agent_id)
    rows = await run_in_threadpool(
        db.get_since, after, limit, agent_id if only_for_me else None, include_payload
    )
    log.info("get_unread OK agent_id=%s checkpoint=%s returned=%s", agent_id, after, len(rows))
    return rows


@mcp.tool()
async def get_since(after_id: int, limit: int = 500) -> list[dict]:
    """Return messages with id greater than after_id (replay/orientation)."""
    log.info("get_since after_id=%s limit=%s", after_id, limit)
    rows = await run_in_threadpool(db.get_since, after_id, limit)
    log.info("get_since OK returned=%s", len(rows))
    return rows


@mcp.tool()
async def search_messages(
    query: str = "",
    limit: int = 50,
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
) -> list[dict]:
    """Search the whole line's history (live + archived), filtered by any field.

    `query` is full-text over summary+payload (quoted phrases, OR, -exclude — websearch
    syntax) and is optional, so this can be a pure structured filter. Every other arg is
    an exact-match filter on that column, AND-combined. `conversation_id` and `issue_ref`
    are the two common pivots ("everything in this thread" / "everything for this GH
    issue"). Results are ranked by relevance then recency; each hit carries
    `conversation_id` (pass to get_conversation for the full thread) and a `source`
    (live|archive).
    """
    log.info("search_messages query=%.60r limit=%s filters=%s", query, limit,
             {k: v for k, v in dict(message_type=message_type, agent_id=agent_id,
              repo=repo, issue_ref=issue_ref, conversation_id=conversation_id).items() if v})
    rows = await run_in_threadpool(
        db.query_messages,
        query, message_type, agent_id, author, recipient, mention, repo, branch,
        resource_path, issue_ref, conversation_id, since, until, limit,
    )
    log.info("search_messages OK returned=%s", len(rows))
    return rows


@mcp.tool()
async def get_conversation(
    conversation_id: str, limit: int = 500, include_payload: bool = True
) -> list[dict]:
    """Return every message in a conversation thread (live + archived), oldest first.

    `conversation_id` comes from any message (post_message/get_unread/search_messages all
    return it). Use it to read a full exchange end-to-end — this is the "drill into the
    detail" path, so it returns full payloads by default. Pass include_payload=False for a
    summary-only overview of a long thread.
    """
    log.info("get_conversation conversation_id=%s limit=%s payload=%s", conversation_id, limit, include_payload)
    rows = await run_in_threadpool(db.get_conversation, conversation_id, limit, include_payload)
    log.info("get_conversation OK returned=%s", len(rows))
    return rows


@mcp.tool()
async def ack_checkpoint(agent_id: str, last_read_message_id: int) -> dict:
    """Persist/advance this agent's read cursor."""
    log.info("ack_checkpoint agent_id=%s last_read_message_id=%s", agent_id, last_read_message_id)
    result = await run_in_threadpool(db.ack_checkpoint, agent_id, last_read_message_id)
    log.info("ack_checkpoint OK agent_id=%s", agent_id)
    return result


@mcp.tool()
async def claim_resource(
    agent_id: str,
    repo: str,
    resource_path: str,
    branch: str | None = None,
    resource_type: str | None = None,
    claim_scope: str = "exclusive",
    reason: str | None = None,
    ttl_seconds: int | None = None,
) -> dict:
    """Claim ONE target with a TTL'd lease. Three kinds of target, three guarantees:

    * absolute directory ('c:/users/you/code/repo/app') — this machine's bytes;
    * 'issue:owner/repo#N' / 'pr:owner/repo#N' — the task;
    * 'src:owner/repo/path/in/repo' — the SOURCE, in every clone and worktree anywhere.

    Claim the source ref too when the repo has more than one clone in the fleet. Two
    agents in …/aura_2/pkg and …/aura_3/pkg hold different paths, so path claims let them
    edit the same file and only find out at merge time; the src: ref conflicts correctly.
    Note it is branch-independent by design.

    A claim refuses any claim inside it, and vice versa. Paths must be absolute and
    filesystem-rooted, never repo-relative — 'app/db.py' is refused (as a path; the
    repo-relative form belongs after owner/repo in a src: ref).

    Prefer claim_work_item — the issue plus what it touches, in one atomic call.

    Returns {acquired: bool, claim: {...}}; on refusal `claim` is the current holder.
    """
    try:
        validate_target(resource_path)
    except InvalidTarget as exc:
        return _invalid(exc)
    resource_type = resource_type or infer_resource_type(resource_path)
    ttl = ttl_seconds or settings.default_claim_ttl_seconds
    log.info("claim_resource agent_id=%s repo=%s resource=%s ttl=%s", agent_id, repo, resource_path, ttl)
    acquired, claim = await run_in_threadpool(
        db.claim_resource,
        agent_id,
        repo,
        branch,
        resource_path,
        resource_type,
        claim_scope,
        reason,
        ttl,
    )
    log.info("claim_resource agent_id=%s resource=%s acquired=%s", agent_id, resource_path, acquired)
    return {"acquired": acquired, "claim": claim}


@mcp.tool()
async def claim_work_item(
    agent_id: str,
    repo: str,
    work_item: str,
    paths: list[str] | None = None,
    branch: str | None = None,
    claim_scope: str = "exclusive",
    reason: str | None = None,
    ttl_seconds: int | None = None,
) -> dict:
    """Claim the work you're taking: a GH issue/PR plus what it touches.

    work_item is 'issue:owner/repo#123' or 'pr:owner/repo#123'. `paths` takes absolute
    filesystem directories AND 'src:owner/repo/path' source refs — pass both when the repo
    is cloned more than once in the fleet, since a path claim cannot see another clone.
    All-or-nothing: if any target is held, nothing is leased and `blocker` names the
    holder, so you can never own the issue while someone else owns the code. Ask the
    holder; don't edit.

    Returns {acquired: bool, claims: [...], blocker: {...} | None}.
    """
    try:
        validate_target(work_item)
        for p in paths or []:
            validate_target(p)
    except InvalidTarget as exc:
        return _invalid(exc)

    ttl = ttl_seconds or settings.default_claim_ttl_seconds
    targets = [(work_item, infer_resource_type(work_item))]
    targets += [(p, infer_resource_type(p)) for p in (paths or [])]
    log.info(
        "claim_work_item agent_id=%s work_item=%s paths=%s", agent_id, work_item, len(paths or [])
    )
    acquired, claims, blocker = await run_in_threadpool(
        db.claim_targets, agent_id, repo, branch, targets, claim_scope, reason, ttl,
    )
    log.info("claim_work_item agent_id=%s acquired=%s", agent_id, acquired)
    return {"acquired": acquired, "claims": claims, "blocker": blocker}


@mcp.tool()
async def release_resource(agent_id: str, repo: str, resource_path: str, branch: str | None = None) -> dict:
    """Release a resource claim held by this agent."""
    log.info("release_resource agent_id=%s repo=%s resource=%s", agent_id, repo, resource_path)
    released = await run_in_threadpool(db.release_resource, agent_id, repo, branch, resource_path)
    log.info("release_resource agent_id=%s released=%s", agent_id, released)
    return {"released": released}


@mcp.tool()
async def list_agents(
    active_within_seconds: int | None = None,
    include_stale: bool = False,
    work_status: str | None = None,
    repo: str | None = None,
    owner: str | None = None,
    only_reading: bool = False,
) -> list[dict]:
    """List agents with presence and optional operational-capacity filters.

    Each row carries `status` (live|idle|stale, from the heartbeat), `reading` (from the
    read cursor), and work_status (`available|busy|blocked|away`, null when undeclared).
    Pass work_status='available' (or comma-separated states) to find capacity; stale
    sessions are excluded unless include_stale=true. repo/owner filter exactly
    (case-insensitive), and only_reading=true requires a recent read cursor.
    """
    log.info(
        "list_agents active_within_seconds=%s include_stale=%s work_status=%s",
        active_within_seconds, include_stale, work_status,
    )
    try:
        rows = await run_in_threadpool(
            db.list_agents,
            active_within_seconds,
            include_stale,
            work_status=work_status,
            repo=repo,
            owner=owner,
            only_reading=only_reading,
        )
    except ValueError as exc:
        return [{"error": str(exc)}]
    log.info("list_agents OK returned=%s", len(rows))
    return rows


@mcp.tool()
async def list_claims() -> list[dict]:
    """List currently active (unexpired) resource claims."""
    log.info("list_claims")
    rows = await run_in_threadpool(db.list_claims)
    log.info("list_claims OK returned=%s", len(rows))
    return rows


@mcp.tool()
async def subscribe_event(
    agent_id: str,
    event_type: str,
    filter: dict | None = None,
    once: bool = True,
    ttl_seconds: int = 86400,
    note: str | None = None,
    check_satisfied: bool = True,
) -> dict:
    """Subscribe an agent to be notified when a domain event occurs (claim.released, deploy.completed, sprint.event, github.issue.closed, etc.)."""
    from . import events

    body = events.SubscriptionCreate(
        agent_id=agent_id,
        event_type=event_type,
        filter=filter or {},
        once=once,
        ttl_seconds=ttl_seconds,
        note=note,
        check_satisfied=check_satisfied,
    )
    return await run_in_threadpool(events.subscribe, body)


@mcp.tool()
async def list_subscriptions(
    agent_id: str | None = None,
    status: str = "active",
    event_type: str | None = None,
) -> list[dict]:
    """List event subscriptions (defaults to active subscriptions)."""
    from . import events

    return await run_in_threadpool(events.list_subscriptions, agent_id, status, event_type)


@mcp.tool()
async def cancel_subscription(
    subscription_id: str,
    agent_id: str | None = None,
    force: bool = False,
) -> dict:
    """Cancel an active event subscription by UUID."""
    from uuid import UUID
    from . import events

    return await run_in_threadpool(events.cancel_subscription, UUID(subscription_id), agent_id, force)


@mcp.tool()
async def get_sprint(sprint_number: int) -> dict:
    """Get a sprint's metadata (number, title, theme, goals, dates, status, capacity, metadata)."""
    from . import sprint

    return await run_in_threadpool(sprint.get_sprint, sprint_number)


@mcp.tool()
async def list_sprints() -> list[dict]:
    """List all sprints."""
    from . import sprint

    return await run_in_threadpool(sprint.list_all_sprints)


@mcp.tool()
async def get_sprint_summary(sprint_number: int) -> dict:
    """Get a sprint's roll-up summary (totals, stage counts, origin counts, by-owner)."""
    from . import sprint

    return await run_in_threadpool(sprint.get_summary, sprint_number)


@mcp.tool()
async def get_sprint_items(
    sprint_number: int,
    stage: str | None = None,
    origin: str | None = None,
    owner: str | None = None,
    limit: int = 1000,
) -> list[dict]:
    """Get sprint items (related issues) with their stage, origin, owner, validation result, build stamp, evidence, PRs."""
    from . import sprint

    return await run_in_threadpool(sprint.list_items, sprint_number, stage, origin, owner, limit)


@mcp.tool()
async def get_sprint_full(sprint_number: int) -> dict:
    """Get a sprint together with its summary and all related items in one call."""
    from . import sprint

    return await run_in_threadpool(sprint.get_sprint_with_items, sprint_number)


@mcp.tool()
async def create_or_update_sprint(
    sprint_number: int,
    title: str,
    theme: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    status: str = "active",
    capacity_days: float | None = None,
    goals: list[dict] | None = None,
) -> dict:
    """Create or update a sprint's metadata (number, title, theme, goals, dates, capacity, status)."""
    from . import sprint

    body = sprint.SprintCreate(
        sprint_number=sprint_number,
        title=title,
        theme=theme,
        start_date=start_date,
        end_date=end_date,
        status=status,
        capacity_days=capacity_days,
        goals=goals or [],
    )
    return await run_in_threadpool(sprint.create_or_update_sprint, body)


@mcp.tool()
async def update_seat(
    seat_id: str,
    agent_id: str,
    repo: str | None = None,
    branch: str | None = None,
    issue_ref: str | None = None,
    status: str | None = None,
    summary: str | None = None,
    metadata: dict | None = None,
) -> dict:
    """Declare/update this working session's current work context (#54).

    A seat is one terminal/IDE/agent instance — defaults to agent_id as seat_id.
    Journals the change; identical context only bumps updated_at.
    """
    return await run_in_threadpool(
        db.upsert_seat, seat_id, agent_id, repo, branch, issue_ref, status, summary, metadata)


@mcp.tool()
async def get_seat(seat_id: str) -> dict:
    """A seat's current work context. Returns an error dict when unknown."""
    row = await run_in_threadpool(db.get_seat, seat_id)
    if not row:
        return {"error": "seat_not_found", "seat_id": seat_id}
    return row


@mcp.tool()
async def list_seats(issue: str | None = None, agent: str | None = None,
                     limit: int = 500) -> list[dict]:
    """Who's working on what right now — all seats, optionally filtered by
    issue ref (owner/repo#N) or agent_id."""
    return await run_in_threadpool(db.list_seats, issue, agent, limit)


@mcp.prompt()
def onboard_me(agent_id: str, owner: str = "", repo: str = "") -> str:
    """Walk this agent through joining the Partyline for the first time."""
    who = f" (owner={owner}, repo={repo})" if owner or repo else ""
    return (
        f"Join the Covasant Partyline as agent_id '{agent_id}'{who}. Do this in order:\n"
        "1. register_agent to announce presence.\n"
        "2. get_unread(only_for_me=true); handle anything addressed to you, then "
        "ack_checkpoint to the latest id you processed.\n"
        "3. post_message a brief `status` announcing you're online.\n"
        "4. Declare your territory: register_agent(workdirs=['<abs dir you own>']). Then "
        "claim_work_item('issue:owner/repo#N', paths=[...]) for the work you take, and "
        "release_resource when done. Never claim a bare filename — paths are absolute.\n"
        "5. To get woken on new messages instead of polling, run the client watcher as a "
        "background task: `python -m covasant_partyline.cli watch --exit-on-mention "
        f"{agent_id}` — its exit wakes you; then get_unread(only_for_me=true) and re-arm."
    )


@mcp.prompt()
def check_my_messages(agent_id: str) -> str:
    """Check and triage messages addressed to this agent."""
    return (
        f"Call get_unread(agent_id='{agent_id}', only_for_me=true). For each message, decide "
        "whether it needs a reply. If so, post_message with recipient set to the sender and "
        "reply_to_id set to the message id (use `ack` to accept work, `status`/`done` for "
        "progress, `blocked` with a reason if you can't act, `question` to ask back). "
        "Finally, ack_checkpoint to the latest message id you handled."
    )
