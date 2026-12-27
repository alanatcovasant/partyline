"""Managing roles (#142): one set of rules behind the API, the CLI, MCP and the dashboard.

An admin's change takes effect at once. The admin proves themselves as a decision maker does: a person with a passkey,
an agent with its key (`deciders.check_key`). Without proof the same call only files a request, which changes nothing
until an admin approves it, so every seat on the shared login may call this. A decision maker is not an admin.

An agent makes its key itself and sends only the hash, for its own seat, so nobody ever copies a key. People get no
key: they use a passkey. `role_changes` is both the queue of requests and the log. scripts/decision_makers.py, which
needs the database owner, makes the first admin and is the way back in.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from . import deciders, passkeys, people

COLUMN = {"decision_maker": "can_decide", "admin": "is_admin"}
Role = Literal["decision_maker", "admin"]
NO_KEY = ""  # never equals the hash of a key


class Change(BaseModel):
    agent_id: str = Field(min_length=1, max_length=200)
    action: Literal["grant", "revoke", "set_key", "reset_passkeys"]
    seat: str = Field(min_length=1, max_length=200)
    role: Role | None = None
    reason: str | None = Field(None, max_length=1000)
    key_hash: str | None = Field(None, pattern="^[0-9a-f]{64}$")

    @field_validator("agent_id", "seat")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def _complete(self):
        if (self.role is not None) != (self.action in ("grant", "revoke")):
            raise ValueError("grant and revoke need a role, and the other actions take none")
        if self.key_hash and self.action not in ("grant", "set_key") or self.action == "set_key" and not self.key_hash:
            raise ValueError("set_key needs a key_hash, grant may have one, and the other actions take none")
        return self


class Decide(BaseModel):
    agent_id: str = Field(min_length=1, max_length=200)
    approve: bool


def _lock(conn) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('partyline.roles'))")


def _public(row: dict) -> dict:
    return {**{k: v for k, v in row.items() if k != "key_hash"}, "with_key": bool(row["key_hash"])}


def _holder(conn, seat: str) -> dict | None:
    return conn.execute("SELECT * FROM decision_makers WHERE agent_id = %s", (seat,)).fetchone()


def _check(conn, c: dict) -> None:
    """Raise unless this change makes sense now. Runs when it is asked for and again when it is approved."""
    seat, holder = c["seat"], _holder(conn, c["seat"])
    registered = conn.execute("SELECT repo FROM agents WHERE agent_id = %s", (seat,)).fetchone()
    if not registered:
        raise LookupError(f"no agent has registered as {seat}")
    if c["key_hash"]:
        if c["requested_by"] != seat:
            raise PermissionError(f"only {seat} itself can bring a key for {seat}")
        if registered["repo"] == people.HUMAN_REPO:
            raise ValueError(f"{seat} is a person, who confirms with a passkey and needs no key")
    has = bool(holder and c["role"] and holder[COLUMN[c["role"]]])
    if c["action"] == "grant" and has and not c["key_hash"]:
        raise ValueError(f"{seat} already has the role {c['role']}")
    if c["action"] == "revoke" and not has:
        raise LookupError(f"{seat} does not have the role {c['role']}")
    if c["action"] == "revoke" and c["role"] == "admin" and deciders.admins(conn) == [seat]:
        raise ValueError(f"{seat} is the last admin; make someone else an admin first")
    if c["action"] in ("set_key", "reset_passkeys") and not holder:
        raise LookupError(f"{seat} has no role")


def _apply(conn, c: dict, admin: str) -> None:
    seat = c["seat"]
    if c["action"] == "grant":
        column = COLUMN[c["role"]]
        conn.execute(f"""INSERT INTO decision_makers (agent_id, key_hash, granted_by, can_decide, is_admin)
                         VALUES (%(seat)s, %(key)s, %(by)s, %(decide)s, %(admin)s)
                         ON CONFLICT (agent_id) DO UPDATE SET {column} = true, granted_by = EXCLUDED.granted_by,
                             granted_at = now(), key_hash = CASE WHEN EXCLUDED.key_hash = '' THEN decision_makers.key_hash
                                                                 ELSE EXCLUDED.key_hash END""",
                     {"seat": seat, "key": c["key_hash"] or NO_KEY, "by": admin,
                      "decide": column == "can_decide", "admin": column == "is_admin"})
    elif c["action"] == "revoke":
        deciders.revoke(conn, seat, c["role"])
    elif c["action"] == "set_key":
        conn.execute("UPDATE decision_makers SET key_hash = %s WHERE agent_id = %s", (c["key_hash"], seat))
    else:
        passkeys.drop(conn, seat, passkeys=True)
    if c["key_hash"]:
        passkeys.drop(conn, seat)


def _describe(c: dict) -> str:
    role = (c["role"] or "").replace("_", " ")
    return {"grant": f"make {c['seat']} {'an' if role == 'admin' else 'a'} {role}", "revoke": f"take the role {role} from {c['seat']}",
            "set_key": f"replace the key of {c['seat']}", "reset_passkeys": f"forget the passkeys of {c['seat']}"}[c["action"]]


def _tell(conn, sender: str, to: list[str], summary: str, detail: str) -> None:
    from . import db

    to = [x for x in dict.fromkeys(to) if x != sender]
    if to:
        db.post_message_conn(conn, sender, "status", None, None, None, None, None, detail, {}, to, None, None, summary,
                             allow_unregistered_recipient=True)


def change(body: Change, proof: str | None = None) -> dict:
    """Make the change when the caller proves it is an admin; without proof, ask the admins for it."""
    from . import db

    with db.get_pool().connection() as conn:
        _lock(conn)
        names = people.resolve(conn, [body.agent_id, body.seat])
        c = {**body.model_dump(), "requested_by": names[body.agent_id], "seat": names[body.seat]}
        who = c["requested_by"]
        if proof and who not in deciders.holders(conn):
            proof = None  # a key that is still waiting for approval proves nothing, so this is a request
        if proof:
            deciders.check_key(conn, who, proof)
            own_key = c["action"] == "set_key" and c["seat"] == who
            if who not in deciders.admins(conn) and not own_key:
                raise PermissionError(f"{who} is not an admin; send this without proof to ask one")
        elif not conn.execute("SELECT 1 FROM agents WHERE agent_id = %s", (who,)).fetchone():
            raise LookupError(f"no agent has registered as {who}")
        elif not deciders.admins(conn):
            raise ValueError("nobody is an admin yet; the database owner makes the first one with scripts/decision_makers.py")
        _check(conn, c)
        # A repeated request replaces the earlier one, because an agent that asks again has made a new key.
        conn.execute("""UPDATE role_changes SET state = 'replaced', decided_at = now()
                         WHERE state = 'open' AND requested_by = %(requested_by)s AND seat = %(seat)s
                           AND action = %(action)s AND role IS NOT DISTINCT FROM %(role)s""", c)
        if proof:
            _apply(conn, c, who)
        row = conn.execute(
            """INSERT INTO role_changes (action, role, seat, key_hash, reason, requested_by, state, decided_by, decided_at)
               VALUES (%(action)s, %(role)s, %(seat)s, %(key_hash)s, %(reason)s, %(requested_by)s, %(state)s,
                       %(by)s, CASE WHEN %(by)s::text IS NULL THEN NULL ELSE now() END) RETURNING *""",
            {**c, "state": "approved" if proof else "open", "by": who if proof else None}).fetchone()
        if not proof:
            _tell(conn, who, deciders.admins(conn), f"Role request {row['id']}: {_describe(c)}",
                  f"Reason: {c['reason'] or 'none given'}. Approve or deny it on the dashboard's Roles page, or with "
                  f"`partyline role approve {row['id']}`.")
        conn.commit()
    return _public(row)


def decide(request_id: int, body: Decide, proof: str | None = None) -> dict:
    """Approve or deny a request. Only an admin with proof can."""
    from . import db

    with db.get_pool().connection() as conn:
        _lock(conn)
        who = people.person_of(conn, body.agent_id.strip())
        if who not in deciders.admins(conn):
            raise PermissionError(f"{who} is not an admin")
        deciders.check_key(conn, who, proof)
        c = conn.execute("SELECT * FROM role_changes WHERE id = %s", (request_id,)).fetchone()
        if not c:
            raise LookupError(f"there is no role request {request_id}")
        if c["state"] != "open":
            raise ValueError(f"role request {request_id} is already {c['state']}")
        if body.approve:
            _check(conn, c)
            _apply(conn, c, who)
        state = "approved" if body.approve else "denied"
        row = conn.execute("UPDATE role_changes SET state = %s, decided_by = %s, decided_at = now() WHERE id = %s RETURNING *",
                           (state, who, request_id)).fetchone()
        _tell(conn, who, [c["requested_by"], c["seat"]], f"Role request {request_id} {state}: {_describe(c)}",
              "It is in effect now." if body.approve else "Nothing was changed.")
        conn.commit()
    return _public(row)


def overview() -> dict:
    """Who has which role, and the requests that wait for an admin."""
    from . import db

    with db.get_pool().connection() as conn:
        holders = conn.execute(
            """SELECT d.agent_id, d.can_decide, d.is_admin, d.granted_by, d.granted_at, d.key_hash <> '' AS has_key,
                      coalesce(a.repo = %s, false) AS person,
                      (SELECT count(*) FROM passkeys p WHERE p.person = d.agent_id) AS passkeys
                 FROM decision_makers d LEFT JOIN agents a USING (agent_id) ORDER BY d.agent_id""",
            (people.HUMAN_REPO,)).fetchall()
        waiting = conn.execute("SELECT * FROM role_changes WHERE state = 'open' ORDER BY id").fetchall()
    return {"holders": [{**{k: v for k, v in h.items() if k not in COLUMN.values()},
                         "roles": [role for role, column in COLUMN.items() if h[column]]} for h in holders],
            "requests": [_public(r) for r in waiting]}


def log(limit: int = 50) -> list[dict]:
    from . import db

    with db.get_pool().connection() as conn:
        return [_public(r) for r in conn.execute(
            "SELECT * FROM role_changes WHERE state <> 'open' ORDER BY decided_at DESC, id DESC LIMIT %s", (limit,)).fetchall()]
