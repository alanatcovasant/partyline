"""Decision makers (#140): seats that may answer a question marked `needs_decision`.

A person has this; an agent normally does not, unless it orchestrates others or is the expert on its subject.
Agent ids are self-declared and a fleet may share one login, so a name proves nothing. Granting therefore issues a
secret key, and only its hash is stored. The key is needed for EVERY answer given under a decision maker's name,
so an ordinary answer "from" one cannot be faked either. A person proves themselves with a passkey instead, which
gives a short session (app/passkeys.py).

Roles are managed by admins (roles.py), who prove themselves the same way. Without that proof the app only takes a
request, so an agent that can call the app cannot promote itself through it. This does not stop someone who uses the
owner's database login or reads another seat's key file.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets

from . import people

HEADER = "X-Partyline-Decision-Key"
SESSION_OVER = "your confirmation has expired; confirm again"


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()  # the key is 256 random bits, so no slow hash is needed


def grant(conn, agent_id: str, role: str = "decision_maker") -> str:
    """Give a registered seat a role, as the database owner, and return its new key. Granting again replaces the key.
    A linked name grants it to the person."""
    from . import passkeys

    agent_id = people.person_of(conn, agent_id)
    if not conn.execute("SELECT 1 FROM agents WHERE agent_id = %s", (agent_id,)).fetchone():
        raise LookupError(f"no agent has registered as {agent_id}")
    passkeys.drop(conn, agent_id)  # a new key ends everything the old one allowed
    key = "pldk_" + secrets.token_urlsafe(32)
    conn.execute(
        """INSERT INTO decision_makers AS d (agent_id, key_hash, granted_by, can_decide, is_admin)
           VALUES (%s, %s, current_user, %s, %s)
           ON CONFLICT (agent_id) DO UPDATE SET key_hash = EXCLUDED.key_hash, granted_by = EXCLUDED.granted_by,
               granted_at = now(), can_decide = d.can_decide OR EXCLUDED.can_decide, is_admin = d.is_admin OR EXCLUDED.is_admin""",
        (agent_id, _hash(key), role == "decision_maker", role == "admin"))
    return key


def revoke(conn, agent_id: str, role: str | None = None) -> bool:
    """Take one role, or all of them. A seat left without any loses its key and passkeys too."""
    from . import passkeys

    agent_id = people.person_of(conn, agent_id)
    had = conn.execute("""UPDATE decision_makers d SET can_decide = d.can_decide AND %(role)s::text = 'admin',
                                 is_admin = d.is_admin AND %(role)s::text = 'decision_maker'
                            FROM decision_makers old
                           WHERE d.agent_id = %(id)s AND old.agent_id = d.agent_id
                       RETURNING old.can_decide, old.is_admin""", {"id": agent_id, "role": role or "all"}).fetchone()
    if conn.execute("DELETE FROM decision_makers WHERE agent_id = %s AND NOT can_decide AND NOT is_admin",
                    (agent_id,)).rowcount:
        passkeys.drop(conn, agent_id, passkeys=True)
    return bool(had) and (role is None or had["can_decide" if role == "decision_maker" else "is_admin"])


def _ids(conn, where: str) -> list[str]:
    return [r["agent_id"] for r in conn.execute(f"SELECT agent_id FROM decision_makers WHERE {where} ORDER BY agent_id").fetchall()]


def names(conn) -> list[str]:
    """The decision makers."""
    return _ids(conn, "can_decide")


def admins(conn) -> list[str]:
    return _ids(conn, "is_admin")


def holders(conn) -> list[str]:
    """Every seat with a role. What is done in such a seat's name needs its proof."""
    return _ids(conn, "true")


def list_names() -> list[str]:
    from . import db

    with db.get_pool().connection() as conn:
        return names(conn)


def check_answer(conn, question: dict, agent_id: str, key: str | None) -> None:
    """Raise PermissionError unless this seat may answer this question with this key."""
    if agent_id in holders(conn):
        check_key(conn, agent_id, key)
    if question["needs_decision"] and agent_id not in names(conn):
        raise PermissionError(f"question {question['id']} needs a decision maker and {agent_id} is not one; "
                              "you can reply to it, which leaves it open")


def check_key(conn, agent_id: str, key: str | None) -> None:
    """Raise PermissionError unless `key`, a decision key or a session from a passkey, proves this seat."""
    from . import passkeys

    row = conn.execute("SELECT key_hash FROM decision_makers WHERE agent_id = %s", (agent_id,)).fetchone()
    if not row:
        raise PermissionError(f"{agent_id} has no role to prove")
    if not key:
        raise PermissionError(f"{agent_id} has a role on this line, so acting as it needs proof: a person confirms with a "
                              "passkey on the dashboard, an agent sends its decision key")
    if key.startswith(passkeys.SESSION_PREFIX):
        if not passkeys.session_ok(conn, agent_id, key):
            raise PermissionError(SESSION_OVER)
        return
    if not hmac.compare_digest(row["key_hash"], _hash(key)):
        raise PermissionError(f"that is not the decision key for {agent_id}")
