"""One person, several names (#142): a person IS their sign-in email; other names they used are linked to it.

The email comes from `auth.sign_in`, which knows what each host can prove. It says whose login is used, not that the person is at the keyboard: agents that share the login carry the same email. So a link that
involves a decision maker also needs that seat's key (deciders.py), and an agent's id can never be linked.

Linked names share one role and one inbox: messages and questions put to any of them are addressed to the person.
This is separate from `owner_aliases`, which agents fill in themselves and which therefore proves nothing.
"""
from __future__ import annotations

from .auth import sign_in

HUMAN_REPO = "dashboard"  # what the dashboard registers people under; agents register a real repo


def signed_in(headers) -> str | None:
    return sign_in(headers).email


def resolve(conn, ids: list[str]) -> dict[str, str]:
    """Each id mapped to the person it is linked to, or to itself."""
    rows = conn.execute("SELECT name, person FROM person_names WHERE name = ANY(%s)", (list(ids),)).fetchall()
    linked = {r["name"]: r["person"] for r in rows}
    return {x: linked.get(x, x) for x in ids}


def person_of(conn, agent_id: str) -> str:
    return resolve(conn, [agent_id])[agent_id]


def address(conn, recipient: str | None, mentions: list[str]) -> tuple[str | None, list[str]]:
    """The addressees of a message with linked names replaced by the person, each once."""
    to = resolve(conn, [x for x in (recipient, *mentions) if x])
    if all(name == person for name, person in to.items()):
        return recipient, mentions
    return to.get(recipient, recipient), list(dict.fromkeys(to.get(m, m) for m in mentions))


def names_of(conn, agent_id: str) -> list[str]:
    """The person first, then every linked name; just the id itself when it is not linked to anything."""
    person = person_of(conn, agent_id)
    return [person, *(r["name"] for r in conn.execute(
        "SELECT name FROM person_names WHERE person = %s ORDER BY name", (person,)).fetchall())]


def _register(conn, person: str) -> None:
    """Make a signed-in person known on the line, so an admin can give them a role. Someone already known stays as they are."""
    conn.execute("""INSERT INTO agents (agent_id, owner, repo, display_name) VALUES (%s, %s, %s, %s)
                    ON CONFLICT (agent_id) DO NOTHING""", (person, person, HUMAN_REPO, f"{person} (human, via dashboard)"))


def as_registered(conn, typed: str) -> str:
    """A person's email as it is registered, which is in lower case, however it was typed. Anything else is returned as it is."""
    row = conn.execute("""SELECT agent_id FROM agents WHERE agent_id = %s OR (agent_id = lower(%s) AND repo = %s)
                           ORDER BY agent_id = %s DESC LIMIT 1""", (typed, typed, HUMAN_REPO, typed)).fetchone() if "@" in typed else None
    return row["agent_id"] if row else typed


def me(person: str | None) -> dict:
    """Who is signed in. The dashboard asks this when it opens, which is also what registers the person (#157)."""
    from . import db, deciders, passkeys

    if not person:
        return {"person": None, "names": [], "decision_maker": False, "admin": False, "passkeys": [], "github": []}
    with db.get_pool().connection() as conn:
        _register(conn, person)
        return {"person": person, "names": names_of(conn, person)[1:], "decision_maker": person in deciders.names(conn),
                "admin": person in deciders.admins(conn),
                "passkeys": passkeys.listed(conn, person),
                "github": [r["login"] for r in conn.execute(
                    "SELECT login FROM github_logins WHERE person = %s ORDER BY login", (person,)).fetchall()]}


def _signed_in(person: str | None) -> str:
    if not person:
        raise PermissionError("this request has no verified sign-in, so there is no person to link a name to")
    return person


def link(person: str | None, name: str, key: str | None = None) -> dict:
    """Make `name` another name of the signed-in person. A role held by either ends up with the person."""
    from . import db, deciders

    person, name = _signed_in(person), name.strip()
    with db.get_pool().connection() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('partyline.person_names'))")
        if name.lower() == person:
            raise ValueError(f"{name} is already your sign-in name")
        seat = conn.execute("SELECT repo FROM agents WHERE agent_id = %s", (name,)).fetchone()
        if not seat:
            raise LookupError(f"nobody has used the name {name} on the line")
        if seat["repo"] != HUMAN_REPO:
            raise PermissionError(f"{name} is an agent, not a person's name")
        if person_of(conn, name) not in (name, person):
            raise ValueError(f"{name} is already linked to someone else")
        if len(names_of(conn, name)) > 1 and person_of(conn, name) == name:
            raise ValueError(f"{name} has names linked to it, so it cannot become another name itself")
        makers = deciders.holders(conn)
        holder = next((x for x in (person, name) if x in makers), None)
        if holder:
            deciders.check_key(conn, holder, key)
        _register(conn, person)
        if holder == person and name in makers:
            conn.execute("""UPDATE decision_makers p SET can_decide = p.can_decide OR n.can_decide, is_admin = p.is_admin OR n.is_admin
                              FROM decision_makers n WHERE p.agent_id = %s AND n.agent_id = %s""", (person, name))
            conn.execute("DELETE FROM decision_makers WHERE agent_id = %s", (name,))  # not revoke(): that resolves to the person
        elif holder == name:
            conn.execute("UPDATE decision_makers SET agent_id = %s WHERE agent_id = %s", (person, name))
        conn.execute("INSERT INTO person_names (name, person) VALUES (%s, %s) ON CONFLICT (name) DO NOTHING", (name, person))
        conn.execute("UPDATE github_logins SET person = %s WHERE person = %s", (person, name))
        conn.execute("""UPDATE questions SET asker = CASE WHEN asker = %(n)s THEN %(p)s ELSE asker END,
                               waiting_on = CASE WHEN waiting_on = %(n)s THEN %(p)s ELSE waiting_on END,
                               mentions = array_replace(mentions, %(n)s, %(p)s)
                         WHERE asker = %(n)s OR waiting_on = %(n)s OR %(n)s = ANY(mentions)""", {"n": name, "p": person})
        conn.commit()
    return me(person)


def unlink(person: str | None, name: str, key: str | None = None) -> dict:
    """Undo a link. The role, and questions already moved, stay with the person."""
    from . import db, deciders

    person = _signed_in(person)
    with db.get_pool().connection() as conn:
        if person in deciders.holders(conn):
            deciders.check_key(conn, person, key)
        if not conn.execute("DELETE FROM person_names WHERE name = %s AND person = %s", (name.strip(), person)).rowcount:
            raise LookupError(f"{name} is not one of your names")
        conn.commit()
    return me(person)
