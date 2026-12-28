"""One person, several names (#142): linked names share one role and one inbox, and only the person can link them."""
import pytest

from test_deciders import HEADER, d  # noqa: F401  (fixture)
from test_questions import q  # noqa: F401  (fixture)


@pytest.fixture()
async def p(d, on_databricks):  # noqa: F811
    """`d` plus a signed-in person and `human`, a name they used on the dashboard."""
    from app import db

    d.email, d.human = d.a.replace("q_a_", "p_") + "@x.com", d.a.replace("q_a_", "human_")
    await d.client.post("/api/agents", json={"agent_id": d.human, "owner": "t", "repo": "dashboard"})

    async def link(name=d.human, email=d.email, key=None, expect=200, method="POST"):
        headers = {**({"X-Forwarded-Email": email} if email else {}), **({HEADER: key} if key else {})}
        r = await (d.client.post("/api/people/me/names", json={"name": name}, headers=headers) if method == "POST" else
                   d.client.delete("/api/people/me/names", params={"name": name}, headers=headers))
        assert r.status_code == expect, r.text
        return r.json()

    d.link = link
    yield d
    with db.get_pool().connection() as conn:
        ids = [d.email, d.human]
        conn.execute("DELETE FROM person_names WHERE person = ANY(%s) OR name = ANY(%s)", (ids, ids))
        conn.execute("DELETE FROM decision_makers WHERE agent_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM agents WHERE agent_id = ANY(%s)", (ids,))
        conn.commit()


def _grant(agent):
    from app import db, deciders

    with db.get_pool().connection() as conn:
        key = deciders.grant(conn, agent)
        conn.commit()
    return key


@pytest.mark.anyio
async def test_linked_names_share_one_role_and_the_person_can_answer(p):
    key = _grant(p.human)                                          # the mix-up: role on one name, answering as another
    asked = await p.ask(needs_decision=True, recipient=p.human)
    assert (await p.answer(asked["id"], p.email, key)).status_code == 403
    await p.link(expect=403)                                       # the shared login alone cannot take over a role
    await p.link(key="pldk_wrong", expect=403)
    out = await p.link(key=key)
    assert out == {"person": p.email, "names": [p.human], "decision_maker": True, "admin": False, "passkeys": [], "github": []}
    listed = (await p.client.get("/api/decision-makers")).json()
    assert p.email in listed and p.human not in listed
    r = await p.answer(asked["id"], p.human, key)                  # either name works now
    assert r.status_code == 200 and r.json()["closed_by"] == p.email


@pytest.mark.anyio
async def test_when_both_names_hold_the_role_the_persons_key_stays(p):
    await p.client.post("/api/agents", json={"agent_id": p.email, "owner": "t", "repo": "dashboard"})
    old, key = _grant(p.human), _grant(p.email)
    await p.link(key=old, expect=403)
    await p.link(key=key)
    asked = await p.ask(needs_decision=True)
    assert (await p.answer(asked["id"], p.human, old)).status_code == 403
    assert (await p.answer(asked["id"], p.human, key)).status_code == 200


@pytest.mark.anyio
async def test_messages_and_questions_to_any_name_reach_the_person(p):
    before = await p.ask(recipient=p.human)
    await p.link()
    after = await p.ask(recipient=p.human, mentions=[p.human, p.email])
    assert (after["waiting_on"], after["mentions"]) == (p.email, [p.email])
    for name in (p.human, p.email):
        assert [x["id"] for x in await p.ls(state="open", waiting_on=name)] == [before["id"], after["id"]]
        assert {before["id"], after["id"]} <= {m["id"] for m in await p.unread(name)}
    mine = await p.ask(agent_id=p.human, recipient=p.b)
    assert mine["asker"] == p.email and [x["id"] for x in await p.ls(asked_by=p.human)] == [mine["id"]]
    await p.act(mine["id"], "withdraw", agent_id=p.email)


@pytest.mark.anyio
async def test_what_cannot_be_linked(p):
    await p.link(email=None, expect=403)                           # nobody is signed in
    await p.link(name=p.b, expect=403)                             # an agent is not a person's name
    await p.link(name="never_seen_" + p.b, expect=404)
    await p.link(name=p.email, expect=409)
    await p.link()
    await p.link()                                                 # again is harmless
    await p.link(email="other_" + p.email, expect=409)             # already someone else's
    await p.link(name=p.email, email="other_" + p.email, expect=409)   # a person with names is not a name
    await p.link(method="DELETE", email="other_" + p.email, expect=404)


@pytest.mark.anyio
async def test_unlinking_leaves_the_role_with_the_person_and_needs_the_key(p):
    key = _grant(p.human)
    await p.link(key=key)
    await p.link(method="DELETE", expect=403)
    assert (await p.link(method="DELETE", key=key)) == {"person": p.email, "names": [], "decision_maker": True, "admin": False, "passkeys": [], "github": []}
    asked = await p.ask(needs_decision=True)
    assert (await p.answer(asked["id"], p.human, key)).status_code == 403


@pytest.mark.anyio
async def test_mcp_acts_for_the_signed_in_person_and_takes_no_key_argument(p, monkeypatch):
    from app import mcp_server as m

    key = _grant(p.human)
    tool = next(t for t in await m.mcp.list_tools() if t.name == "person_names")
    assert set(tool.inputSchema["properties"]) == {"action", "name"}
    assert (await m.person_names())["person"] is None              # no request behind the call: nobody is signed in
    monkeypatch.setattr(m, "_headers", lambda: {"x-forwarded-email": p.email.upper()})
    assert (await m.person_names("link", p.human))["error"] == "not_allowed"
    from app import deciders
    monkeypatch.setattr(m, "_headers", lambda: {"x-forwarded-email": p.email, deciders.HEADER: key})
    assert (await m.person_names("link", p.human))["names"] == [p.human]
    assert (await m.person_names("unlink", p.human))["names"] == []
    assert (await m.person_names("delete", p.human))["error"] == "refused"


@pytest.mark.anyio
@pytest.mark.parametrize("markers", [{}, {"DATABRICKS_APP_NAME": "x"}, {"DATABRICKS_HOST": "https://x", "DATABRICKS_APP_PORT": "1"}])
async def test_on_any_other_host_a_forged_email_is_ignored(client, monkeypatch, markers):
    for name in ("DATABRICKS_APP_NAME", "DATABRICKS_APP_URL", "DATABRICKS_APP_PORT"):
        monkeypatch.delenv(name, raising=False)
    for name, value in markers.items():
        monkeypatch.setenv(name, value)
    forged = {"X-Forwarded-Email": "boss@x.com", "X-Forwarded-Preferred-Username": "Boss"}
    assert (await client.get("/api/people/me", headers=forged)).json()["person"] is None
    assert (await client.get("/api/whoami", headers=forged)).json() == {"user_name": None, "email": None}
    everyone = (await client.get("/api/agents", params={"include_stale": True})).json()
    assert "boss@x.com" not in [a["agent_id"] for a in everyone]
    r = await client.post("/api/people/me/names", json={"name": "anything"}, headers=forged)
    assert r.status_code == 403 and "verified sign-in" in r.text


@pytest.mark.anyio
async def test_a_decision_works_without_any_sign_in(d):  # noqa: F811
    """Other hosts lose only the prefilled name and linking: the key is what proves a decision maker."""
    asked = await d.ask(needs_decision=True)
    assert (await d.answer(asked["id"], d.boss, d.key)).status_code == 200


@pytest.mark.anyio
async def test_linking_the_same_name_again_keeps_the_role(p):
    await p.client.post("/api/agents", json={"agent_id": p.email, "owner": "t", "repo": "dashboard"})
    key = _grant(p.email)
    await p.link(key=key)
    assert (await p.link(key=key))["decision_maker"] is True


@pytest.mark.anyio
async def test_opening_the_dashboard_registers_the_person_once_and_without_a_role(p):
    from app import db

    def row():
        with db.get_pool().connection() as conn:
            return conn.execute("SELECT * FROM agents WHERE agent_id = %s", (p.email,)).fetchone()

    assert row() is None
    signed_in = {"X-Forwarded-Email": p.email.upper()}
    me = (await p.client.get("/api/people/me", headers=signed_in)).json()
    assert (me["person"], me["decision_maker"], me["admin"]) == (p.email, False, False)
    first = row()
    assert (first["owner"], first["repo"]) == (p.email, "dashboard")
    await p.client.get("/api/people/me", headers=signed_in)
    assert row() == first
    assert p.email not in (await p.client.get("/api/decision-makers")).json()
