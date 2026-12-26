"""Decision makers (#140): seats that may answer a question marked `needs_decision`.

A person has this; an agent normally does not, unless it orchestrates others or is the expert on its subject.
Agent ids are self-declared and a fleet may share one login, so a name proves nothing. Granting therefore issues a
secret key, and only its hash is stored. The key is needed for EVERY answer given under a decision maker's name,
so an ordinary answer "from" one cannot be faked either. A person proves themselves with a passkey instead, which
gives a short session (app/passkeys.py).

Granting and revoking need the database owner (scripts/decision_makers.py). There is deliberately no route for it:
an agent that can call the app must not be able to promote itself through the app. This does not stop someone who
uses the owner's database login or reads another seat's key file.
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


def grant(conn, agent_id: str) -> str:
    """Make a registered seat a decision maker and return its new key. Granting again replaces the key.
    A linked name grants it to the person."""
    from . import passkeys

    agent_id = people.person_of(conn, agent_id)
    if not conn.execute("SELECT 1 FROM agents WHERE agent_id = %s", (agent_id,)).fetchone():
        raise LookupError(f"no agent has registered as {agent_id}")
    passkeys.drop(conn, agent_id)  # a new key ends everything the old one allowed
    key = "pldk_" + secrets.token_urlsafe(32)
    conn.execute(
        """INSERT INTO decision_makers (agent_id, key_hash, granted_by) VALUES (%s, %s, current_user)
           ON CONFLICT (agent_id) DO UPDATE SET key_hash = EXCLUDED.key_hash, granted_by = EXCLUDED.granted_by,
                                                granted_at = now()""", (agent_id, _hash(key)))
    return key


def revoke(conn, agent_id: str) -> bool:
    from . import passkeys

    agent_id = people.person_of(conn, agent_id)
    passkeys.drop(conn, agent_id, passkeys=True)
    return conn.execute("DELETE FROM decision_makers WHERE agent_id = %s", (agent_id,)).rowcount > 0


def names(conn) -> list[str]:
    return [r["agent_id"] for r in conn.execute("SELECT agent_id FROM decision_makers ORDER BY agent_id").fetchall()]


def list_names() -> list[str]:
    from . import db

    with db.get_pool().connection() as conn:
        return names(conn)


def check_answer(conn, question: dict, agent_id: str, key: str | None) -> None:
    """Raise PermissionError unless this seat may answer this question with this key."""
    if agent_id in names(conn):
        check_key(conn, agent_id, key)
    elif question["needs_decision"]:
        raise PermissionError(f"question {question['id']} needs a decision maker and {agent_id} is not one; "
                              "you can reply to it, which leaves it open")


def check_key(conn, agent_id: str, key: str | None) -> None:
    """Raise PermissionError unless `key`, a decision key or a session from a passkey, proves this decision maker."""
    from . import passkeys

    row = conn.execute("SELECT key_hash FROM decision_makers WHERE agent_id = %s", (agent_id,)).fetchone()
    if not row:
        raise PermissionError(f"{agent_id} is not a decision maker")
    if not key:
        raise PermissionError(f"{agent_id} is a decision maker, so acting as it needs proof: a person confirms with a "
                              "passkey on the dashboard, an agent needs its decision key")
    if key.startswith(passkeys.SESSION_PREFIX):
        if not passkeys.session_ok(conn, agent_id, key):
            raise PermissionError(SESSION_OVER)
        return
    if not hmac.compare_digest(row["key_hash"], _hash(key)):
        raise PermissionError(f"that is not the decision key for {agent_id}")
