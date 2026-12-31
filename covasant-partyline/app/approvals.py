"""Scoped, expiring approvals that scripts can check atomically (#147).

Built alongside decision questions (#140): same decision-maker role and proof header,
but scoped to an exact `(action, target, commit_sha)` tuple with a TTL (4 hours default),
single-use consumption via `SELECT ... FOR UPDATE`, and no self-approval.

Scripts call `POST /api/approvals/check` (or `partyline approval check --action ... --target ... --commit ...`)
which fails closed (non-zero exit / non-200) on unknown, denied, withdrawn, expired, used, or
unreachable states.
"""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

from . import deciders, people

DEFAULT_TTL_SECONDS = 4 * 3600  # 4 hours
MAX_TTL_SECONDS = 7 * 24 * 3600


class ApprovalRequest(BaseModel):
    agent_id: str = Field(min_length=1, max_length=200)
    action: str = Field(min_length=1, max_length=100)
    target: str = Field(min_length=1, max_length=200)
    commit_sha: str | None = Field(None, max_length=200)
    reason: str | None = Field(None, max_length=1000)
    ttl_seconds: int = Field(DEFAULT_TTL_SECONDS, ge=1, le=MAX_TTL_SECONDS)

    @field_validator("agent_id", "action", "target")
    @classmethod
    def _strip_req(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("must not be empty")
        return s

    @field_validator("commit_sha")
    @classmethod
    def _strip_commit(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        return s or None


class ApprovalDecision(BaseModel):
    agent_id: str = Field(min_length=1, max_length=200)
    approve: bool
    reason: str | None = Field(None, max_length=1000)
    ttl_seconds: int | None = Field(None, ge=1, le=MAX_TTL_SECONDS)

    @field_validator("agent_id")
    @classmethod
    def _strip_agent(cls, v: str) -> str:
        return v.strip()


class ApprovalWithdraw(BaseModel):
    agent_id: str = Field(min_length=1, max_length=200)
    reason: str | None = Field(None, max_length=1000)

    @field_validator("agent_id")
    @classmethod
    def _strip_agent(cls, v: str) -> str:
        return v.strip()


class ApprovalCheck(BaseModel):
    action: str = Field(min_length=1, max_length=100)
    target: str = Field(min_length=1, max_length=200)
    commit_sha: str | None = Field(None, max_length=200)
    approval_id: int | None = None
    used_by: str | None = Field(None, max_length=200)
    used_note: str | None = Field(None, max_length=1000)

    @field_validator("action", "target")
    @classmethod
    def _strip_req(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("must not be empty")
        return s

    @field_validator("commit_sha")
    @classmethod
    def _strip_commit(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        return s or None


_COLS = """id, requester, action, target, commit_sha, reason, state, ttl_seconds,
           decided_by, decided_at, decision_reason, expires_at,
           used_by, used_at, used_note, created_at"""


def request_approval(body: ApprovalRequest) -> dict:
    from . import db

    with db.get_pool().connection() as conn:
        who = people.person_of(conn, body.agent_id)
        db.check_not_blocked_or_retired(conn, body.agent_id, "requesting approval")
        row = conn.execute(
            f"""INSERT INTO approvals (requester, action, target, commit_sha, reason, state, ttl_seconds)
                VALUES (%s, %s, %s, %s, %s, 'open', %s)
                RETURNING {_COLS}""",
            (who, body.action, body.target, body.commit_sha, body.reason, body.ttl_seconds),
        ).fetchone()
        makers = [m for m in deciders.names(conn) if m != who]
        if makers:
            scope = f"{body.action} {body.target}" + (f" @ {body.commit_sha}" if body.commit_sha else "")
            db.post_message_conn(
                conn, who, "status", None, None, None, None, None,
                f"Reason: {body.reason or 'none given'}. Approve or deny approval #{row['id']}.",
                {"approval_id": row["id"]}, makers, None, None,
                f"Approval request {row['id']}: {scope}",
                allow_unregistered_recipient=True,
            )
        conn.commit()
    return row


def list_approvals(
    state: str | None = None,
    action: str | None = None,
    target: str | None = None,
    limit: int = 100,
) -> list[dict]:
    from . import db

    conds: list[str] = []
    params: dict = {"limit": limit}
    if state:
        conds.append("state = %(state)s")
        params["state"] = state
    if action:
        conds.append("action = %(action)s")
        params["action"] = action
    if target:
        conds.append("target = %(target)s")
        params["target"] = target
    where = "WHERE " + " AND ".join(conds) if conds else ""
    with db.get_pool().connection() as conn:
        return conn.execute(
            f"SELECT {_COLS} FROM approvals {where} ORDER BY id DESC LIMIT %(limit)s",
            params,
        ).fetchall()


def get_approval(approval_id: int) -> dict:
    from . import db

    with db.get_pool().connection() as conn:
        row = conn.execute(f"SELECT {_COLS} FROM approvals WHERE id = %s", (approval_id,)).fetchone()
    if not row:
        raise LookupError(f"no approval {approval_id}")
    return row


def decide_approval(approval_id: int, body: ApprovalDecision, proof: str | None = None) -> dict:
    from . import db

    with db.get_pool().connection() as conn:
        who = people.person_of(conn, body.agent_id)
        db.check_not_blocked_or_retired(conn, body.agent_id, "deciding approvals")
        if who not in deciders.names(conn):
            raise PermissionError(f"{who} is not a decision maker")
        deciders.check_key(conn, who, proof)
        row = conn.execute(f"SELECT {_COLS} FROM approvals WHERE id = %s FOR UPDATE", (approval_id,)).fetchone()
        if not row:
            raise LookupError(f"no approval {approval_id}")
        if row["state"] != "open":
            raise ValueError(f"approval {approval_id} is already {row['state']}")
        if body.approve and who == row["requester"]:
            raise PermissionError(f"{who} cannot approve their own request")
        if body.approve:
            ttl = row["ttl_seconds"]
            if body.ttl_seconds is not None:
                if body.ttl_seconds > ttl:
                    raise ValueError(f"approver may only shorten ttl_seconds (requested {ttl}s, got {body.ttl_seconds}s)")
                ttl = body.ttl_seconds
            updated = conn.execute(
                f"""UPDATE approvals
                       SET state = 'approved', decided_by = %s, decided_at = now(),
                           decision_reason = %s, ttl_seconds = %s,
                           expires_at = now() + make_interval(secs => %s)
                     WHERE id = %s
                 RETURNING {_COLS}""",
                (who, body.reason, ttl, ttl, approval_id),
            ).fetchone()
        else:
            updated = conn.execute(
                f"""UPDATE approvals
                       SET state = 'denied', decided_by = %s, decided_at = now(),
                           decision_reason = %s
                     WHERE id = %s
                 RETURNING {_COLS}""",
                (who, body.reason, approval_id),
            ).fetchone()
        conn.commit()
    return updated


def withdraw_approval(approval_id: int, body: ApprovalWithdraw) -> dict:
    from . import db

    with db.get_pool().connection() as conn:
        who = people.person_of(conn, body.agent_id)
        row = conn.execute(f"SELECT {_COLS} FROM approvals WHERE id = %s FOR UPDATE", (approval_id,)).fetchone()
        if not row:
            raise LookupError(f"no approval {approval_id}")
        if row["requester"] != who:
            raise PermissionError(f"only the requester ({row['requester']}) can withdraw approval {approval_id}")
        if row["state"] not in ("open", "approved"):
            raise ValueError(f"approval {approval_id} is already {row['state']}")
        updated = conn.execute(
            f"""UPDATE approvals
                   SET state = 'withdrawn', decision_reason = COALESCE(%s, decision_reason)
                 WHERE id = %s
             RETURNING {_COLS}""",
            (body.reason, approval_id),
        ).fetchone()
        conn.commit()
    return updated


def check_and_consume(body: ApprovalCheck) -> dict:
    """Atomically verify and consume one matching approval.

    Fails with LookupError (404) if none matches the exact (action, target, commit_sha),
    or ValueError (409) with the specific reason (denied, withdrawn, expired, used, open).
    """
    from . import db

    with db.get_pool().connection() as conn:
        if body.approval_id is not None:
            row = conn.execute(
                f"""SELECT {_COLS}, (expires_at IS NOT NULL AND expires_at <= now()) AS is_expired
                      FROM approvals WHERE id = %s FOR UPDATE""",
                (body.approval_id,),
            ).fetchone()
            if not row:
                raise LookupError(f"no approval {body.approval_id}")
            if (
                row["action"] != body.action
                or row["target"] != body.target
                or row["commit_sha"] != body.commit_sha
            ):
                raise ValueError(
                    f"approval {body.approval_id} is scoped to "
                    f"{row['action']} {row['target']} @ {row['commit_sha']!r}, not "
                    f"{body.action} {body.target} @ {body.commit_sha!r}"
                )
        else:
            row = conn.execute(
                f"""SELECT {_COLS}, (expires_at IS NOT NULL AND expires_at <= now()) AS is_expired
                      FROM approvals
                     WHERE action = %s AND target = %s AND commit_sha IS NOT DISTINCT FROM %s
                     ORDER BY (state = 'approved' AND expires_at > now()) DESC, id DESC
                     LIMIT 1
                     FOR UPDATE""",
                (body.action, body.target, body.commit_sha),
            ).fetchone()
            if not row:
                raise LookupError(
                    f"no approval found for {body.action} {body.target} @ {body.commit_sha!r}"
                )
        if row["state"] == "used":
            raise ValueError(f"approval {row['id']} was already used by {row['used_by'] or 'unknown'}")
        if row["state"] == "denied":
            raise ValueError(f"approval {row['id']} was denied: {row['decision_reason'] or 'no reason given'}")
        if row["state"] == "withdrawn":
            raise ValueError(f"approval {row['id']} was withdrawn")
        if row["state"] == "open":
            raise ValueError(f"approval {row['id']} is still open and awaiting a decision")
        if row["is_expired"]:
            raise ValueError(f"approval {row['id']} expired at {row['expires_at']}")
        updated = conn.execute(
            f"""UPDATE approvals
                   SET state = 'used', used_by = %s, used_at = now(), used_note = %s
                 WHERE id = %s
             RETURNING {_COLS}""",
            (body.used_by, body.used_note, row["id"]),
        ).fetchone()
        conn.commit()
    return {"ok": True, "approval": updated}
