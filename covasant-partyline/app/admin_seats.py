"""Admin seat controls (#143): list, edit, retire/restore, block/unblock, and release claims.

Every mutation requires an admin's proof (a person's passkey session or an agent's decision key,
same as `app/roles.py`). Non-admins and unproved callers are refused with 403 — unlike role
requests, seat controls do not queue open requests. Every change is appended to `role_changes`
so `GET /api/roles/log` and `partyline role log` show one unified admin log.

Retiring a seat hides it from roster lists, blocks addressing it, releases its claims, and
surfaces its open questions for reassignment — without ever deleting messages, answers, or
history. Blocking a seat stops it from posting, claiming, and answering, returning the reason.
"""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

from . import deciders, people


class EditSeat(BaseModel):
    agent_id: str = Field(min_length=1, max_length=200)
    display_name: str | None = Field(None, max_length=200)
    owner: str | None = Field(None, min_length=1, max_length=200)
    reason: str | None = Field(None, max_length=1000)

    @field_validator("agent_id")
    @classmethod
    def _strip_agent(cls, v: str) -> str:
        return v.strip()


class StateChange(BaseModel):
    agent_id: str = Field(min_length=1, max_length=200)
    reason: str | None = Field(None, max_length=1000)

    @field_validator("agent_id")
    @classmethod
    def _strip_agent(cls, v: str) -> str:
        return v.strip()


class ReleaseSeatClaim(BaseModel):
    agent_id: str = Field(min_length=1, max_length=200)
    resource_path: str | None = Field(None, min_length=1, max_length=1000)
    claim_id: str | None = Field(None, min_length=1, max_length=100)
    reason: str | None = Field(None, max_length=1000)

    @field_validator("agent_id")
    @classmethod
    def _strip_agent(cls, v: str) -> str:
        return v.strip()


def _require_admin(conn, agent_id: str, proof: str | None) -> str:
    who = people.person_of(conn, agent_id)
    if who not in deciders.admins(conn):
        raise PermissionError(f"{who} is not an admin")
    deciders.check_key(conn, who, proof)
    return who


def _lock(conn) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('partyline.admin_seats'))")


def _get_agent_row(conn, seat: str) -> dict:
    row = conn.execute(
        """SELECT agent_id, owner, repo, branch, display_name, harness, model,
                  owner_email, owner_display_name, registered_at, last_heartbeat,
                  work_status, work_status_note, work_status_issue_ref,
                  retired_at, retired_reason, retired_by,
                  blocked_at, blocked_reason, blocked_by
             FROM agents WHERE agent_id = %s FOR UPDATE""",
        (seat,),
    ).fetchone()
    if not row:
        raise LookupError(f"no agent has registered as {seat}")
    return row


def _log(conn, action: str, seat: str, admin: str, reason: str | None = None, detail: str | None = None) -> None:
    conn.execute(
        """INSERT INTO role_changes (action, seat, reason, requested_by, state, decided_by, decided_at, detail)
           VALUES (%s, %s, %s, %s, 'approved', %s, now(), %s)""",
        (action, seat, reason, admin, admin, detail),
    )


def _open_questions_for(conn, seat: str) -> list[dict]:
    return conn.execute(
        """SELECT id, asker, waiting_on, issue_ref, question, needs_decision, created_at
             FROM questions
            WHERE state = 'open' AND (waiting_on = %s OR asker = %s)
            ORDER BY id""",
        (seat, seat),
    ).fetchall()


def _claims_for(conn, seat: str) -> list[dict]:
    return conn.execute(
        """SELECT id::text AS id, repo, branch, resource_path, resource_type, claim_scope, reason, expires_at, created_at
             FROM claims
            WHERE agent_id = %s
            ORDER BY created_at""",
        (seat,),
    ).fetchall()


def _roles_map(conn) -> dict[str, list[str]]:
    rows = conn.execute("SELECT agent_id, can_decide, is_admin FROM decision_makers").fetchall()
    out: dict[str, list[str]] = {}
    for r in rows:
        roles: list[str] = []
        if r["can_decide"]:
            roles.append("decision_maker")
        if r["is_admin"]:
            roles.append("admin")
        out[r["agent_id"]] = roles
    return out


def list_seats(
    *,
    include_retired: bool = True,
    q: str | None = None,
    owner: str | None = None,
    repo: str | None = None,
    state: str | None = None,
) -> list[dict]:
    """List every registered seat with owner, repo, last seen, roles, claims, and open questions."""
    from . import db

    conds: list[str] = []
    params: dict = {}
    if not include_retired:
        conds.append("a.retired_at IS NULL")
    if state == "retired":
        conds.append("a.retired_at IS NOT NULL")
    elif state == "blocked":
        conds.append("a.blocked_at IS NOT NULL")
    elif state == "active":
        conds.append("a.retired_at IS NULL AND a.blocked_at IS NULL")
    elif state is not None:
        raise ValueError("state must be one of: active, retired, blocked")
    if owner and owner.strip():
        conds.append("lower(a.owner) = lower(%(owner)s)")
        params["owner"] = owner.strip()
    if repo and repo.strip():
        conds.append("lower(a.repo) = lower(%(repo)s)")
        params["repo"] = repo.strip()
    if q and q.strip():
        conds.append(
            "(a.agent_id ILIKE %(q)s OR COALESCE(a.display_name, '') ILIKE %(q)s "
            "OR a.owner ILIKE %(q)s OR a.repo ILIKE %(q)s)"
        )
        params["q"] = f"%{q.strip()}%"
    where = "WHERE " + " AND ".join(conds) if conds else ""

    with db.get_pool().connection() as conn:
        rows = conn.execute(
            f"""SELECT a.agent_id, a.owner, a.repo, a.branch, a.display_name,
                       a.harness, a.model, a.owner_email, a.owner_display_name,
                       a.registered_at, a.last_heartbeat,
                       a.work_status, a.work_status_note, a.work_status_issue_ref,
                       a.retired_at, a.retired_reason, a.retired_by,
                       a.blocked_at, a.blocked_reason, a.blocked_by,
                       EXTRACT(EPOCH FROM (now() - a.last_heartbeat))::BIGINT AS heartbeat_age_seconds
                  FROM agents a
                  {where}
                 ORDER BY a.retired_at IS NOT NULL, a.last_heartbeat DESC""",
            params,
        ).fetchall()
        roles = _roles_map(conn)
        claims_rows = conn.execute(
            "SELECT id::text AS id, agent_id, repo, branch, resource_path, resource_type, reason, expires_at FROM claims ORDER BY created_at"
        ).fetchall()
        q_rows = conn.execute(
            """SELECT id, asker, waiting_on, issue_ref, question, needs_decision, created_at
                 FROM questions WHERE state = 'open' ORDER BY id"""
        ).fetchall()

    claims_by: dict[str, list[dict]] = {}
    for c in claims_rows:
        claims_by.setdefault(c["agent_id"], []).append({k: v for k, v in c.items() if k != "agent_id"})

    qs_by: dict[str, list[dict]] = {}
    for qr in q_rows:
        for aid in {qr["asker"], qr["waiting_on"]}:
            if aid:
                qs_by.setdefault(aid, []).append(qr)

    out: list[dict] = []
    for r in rows:
        aid = r["agent_id"]
        out.append({
            **r,
            "roles": roles.get(aid, []),
            "claims": claims_by.get(aid, []),
            "open_questions": qs_by.get(aid, []),
            "retired": r["retired_at"] is not None,
            "blocked": r["blocked_at"] is not None,
        })
    return out


def edit_seat(seat: str, body: EditSeat, proof: str | None = None) -> dict:
    from . import db

    seat = seat.strip()
    if body.display_name is None and body.owner is None:
        raise ValueError("pass display_name and/or owner to edit")
    with db.get_pool().connection() as conn:
        _lock(conn)
        admin = _require_admin(conn, body.agent_id, proof)
        cur = _get_agent_row(conn, seat)
        changes: list[str] = []
        new_display = cur["display_name"] if body.display_name is None else (body.display_name.strip() or None)
        new_owner = cur["owner"] if body.owner is None else body.owner.strip()
        if new_display != cur["display_name"]:
            changes.append(f"display_name: {cur['display_name']!r} -> {new_display!r}")
        if new_owner != cur["owner"]:
            changes.append(f"owner: {cur['owner']!r} -> {new_owner!r}")
        updated = conn.execute(
            """UPDATE agents SET display_name = %s, owner = %s WHERE agent_id = %s
               RETURNING agent_id, owner, repo, branch, display_name,
                         retired_at, retired_reason, retired_by,
                         blocked_at, blocked_reason, blocked_by""",
            (new_display, new_owner, seat),
        ).fetchone()
        _log(conn, "seat_edit", seat, admin, body.reason, "; ".join(changes) or "no change")
        conn.commit()
    return updated


def retire_seat(seat: str, body: StateChange, proof: str | None = None) -> dict:
    from . import db

    seat = seat.strip()
    reason = (body.reason or "").strip() or None
    with db.get_pool().connection() as conn:
        _lock(conn)
        admin = _require_admin(conn, body.agent_id, proof)
        cur = _get_agent_row(conn, seat)
        if cur["retired_at"] is not None:
            raise ValueError(f"seat {seat} is already retired")
        updated = conn.execute(
            """UPDATE agents
                  SET retired_at = now(), retired_reason = %s, retired_by = %s
                WHERE agent_id = %s
            RETURNING agent_id, owner, repo, branch, display_name,
                      retired_at, retired_reason, retired_by,
                      blocked_at, blocked_reason, blocked_by""",
            (reason, admin, seat),
        ).fetchone()
        released = conn.execute(
            """DELETE FROM claims WHERE agent_id = %s
               RETURNING id::text AS id, repo, resource_path, resource_type""",
            (seat,),
        ).fetchall()
        for c in released:
            db.enqueue_sprint_refresh_path(conn, c["resource_path"], reason="seat-retired",
                                           source="admin", requested_by=admin)
        open_qs = _open_questions_for(conn, seat)
        detail = f"released {len(released)} claim(s); {len(open_qs)} open question(s) for reassignment"
        _log(conn, "seat_retire", seat, admin, reason, detail)
        conn.commit()
    return {**updated, "released_claims": released, "open_questions": open_qs}


def restore_seat(seat: str, body: StateChange, proof: str | None = None) -> dict:
    from . import db

    seat = seat.strip()
    reason = (body.reason or "").strip() or None
    with db.get_pool().connection() as conn:
        _lock(conn)
        admin = _require_admin(conn, body.agent_id, proof)
        cur = _get_agent_row(conn, seat)
        if cur["retired_at"] is None:
            raise ValueError(f"seat {seat} is not retired")
        updated = conn.execute(
            """UPDATE agents
                  SET retired_at = NULL, retired_reason = NULL, retired_by = NULL
                WHERE agent_id = %s
            RETURNING agent_id, owner, repo, branch, display_name,
                      retired_at, retired_reason, retired_by,
                      blocked_at, blocked_reason, blocked_by""",
            (seat,),
        ).fetchone()
        _log(conn, "seat_restore", seat, admin, reason)
        conn.commit()
    return updated


def block_seat(seat: str, body: StateChange, proof: str | None = None) -> dict:
    from . import db

    seat = seat.strip()
    reason = (body.reason or "").strip()
    if not reason:
        raise ValueError("blocking a seat requires a reason")
    with db.get_pool().connection() as conn:
        _lock(conn)
        admin = _require_admin(conn, body.agent_id, proof)
        cur = _get_agent_row(conn, seat)
        if cur["blocked_at"] is not None:
            raise ValueError(f"seat {seat} is already blocked")
        updated = conn.execute(
            """UPDATE agents
                  SET blocked_at = now(), blocked_reason = %s, blocked_by = %s
                WHERE agent_id = %s
            RETURNING agent_id, owner, repo, branch, display_name,
                      retired_at, retired_reason, retired_by,
                      blocked_at, blocked_reason, blocked_by""",
            (reason, admin, seat),
        ).fetchone()
        _log(conn, "seat_block", seat, admin, reason)
        conn.commit()
    return updated


def unblock_seat(seat: str, body: StateChange, proof: str | None = None) -> dict:
    from . import db

    seat = seat.strip()
    reason = (body.reason or "").strip() or None
    with db.get_pool().connection() as conn:
        _lock(conn)
        admin = _require_admin(conn, body.agent_id, proof)
        cur = _get_agent_row(conn, seat)
        if cur["blocked_at"] is None:
            raise ValueError(f"seat {seat} is not blocked")
        updated = conn.execute(
            """UPDATE agents
                  SET blocked_at = NULL, blocked_reason = NULL, blocked_by = NULL
                WHERE agent_id = %s
            RETURNING agent_id, owner, repo, branch, display_name,
                      retired_at, retired_reason, retired_by,
                      blocked_at, blocked_reason, blocked_by""",
            (seat,),
        ).fetchone()
        _log(conn, "seat_unblock", seat, admin, reason)
        conn.commit()
    return updated


def release_seat_claim(seat: str, body: ReleaseSeatClaim, proof: str | None = None) -> dict:
    from . import db, targets

    seat = seat.strip()
    if not body.claim_id and not body.resource_path:
        raise ValueError("pass claim_id or resource_path to release")
    reason = (body.reason or "").strip() or None
    with db.get_pool().connection() as conn:
        _lock(conn)
        admin = _require_admin(conn, body.agent_id, proof)
        _get_agent_row(conn, seat)
        if body.claim_id:
            row = conn.execute(
                """DELETE FROM claims WHERE id = %s::uuid AND agent_id = %s
                   RETURNING id::text AS id, repo, resource_path, resource_type""",
                (body.claim_id.strip(), seat),
            ).fetchone()
        else:
            rp = body.resource_path.strip()
            match_sql = "lower(resource_path) = lower(%s)" if targets.is_work_item(rp) else "resource_path = %s"
            row = conn.execute(
                f"""DELETE FROM claims WHERE {match_sql} AND agent_id = %s
                    RETURNING id::text AS id, repo, resource_path, resource_type""",
                (rp, seat),
            ).fetchone()
        if not row:
            raise LookupError(f"seat {seat} does not hold that claim")
        db.enqueue_sprint_refresh_path(conn, row["resource_path"], reason="claim-released-by-admin",
                                       source="admin", requested_by=admin)
        _log(conn, "seat_release_claim", seat, admin, reason, f"released {row['resource_path']}")
        conn.commit()
    return {"released": True, "seat": seat, "claim": row}
