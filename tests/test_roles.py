"""Admins manage roles (#142): with proof a change takes effect, without it the change is only a request."""
import hashlib

import pytest

from test_deciders import HEADER, d  # noqa: F401  (fixture)
from test_questions import q  # noqa: F401  (fixture)


def _hash(key):
    return hashlib.sha256(key.encode()).hexdigest()


@pytest.fixture()
async def r(d):  # noqa: F811
    """`d` plus `chief`, the only admin in this database; `boss` stays a decision maker who is not an admin."""
    from app import db, deciders

    d.chief = d.a.replace("q_a_", "q_chief_")
    await d.client.post("/api/agents", json={"agent_id": d.chief, "owner": "t", "repo": d.repo})
    with db.get_pool().connection() as conn:
        assert deciders.admins(conn) == []
        d.chief_key = deciders.grant(conn, d.chief, "admin")
        conn.commit()

    async def change(action, seat, role="decision_maker", by=d.chief, key=None, expect=200, **more):
        body = {"agent_id": by, "action": action, "seat": seat, **({"role": role} if role else {}), **more}
        res = await d.client.post("/api/roles/changes", json=body, headers={HEADER: key} if key else {})
        assert res.status_code == expect, res.text
        return res.json()

    async def decide(request, approve=True, by=d.chief, key=d.chief_key, expect=200):
        res = await d.client.post(f"/api/roles/requests/{request}/decide", json={"agent_id": by, "approve": approve},
                                  headers={HEADER: key} if key else {})
        assert res.status_code == expect, res.text
        return res.json()

    async def roles_of(seat):
        rows = (await d.client.get("/api/roles")).json()["holders"]
        return next((x["roles"] for x in rows if x["agent_id"] == seat), [])

    d.change, d.decide, d.roles_of = change, decide, roles_of
    yield d
    with db.get_pool().connection() as conn:
        seats = [d.a, d.b, d.boss, d.chief]
        conn.execute("DELETE FROM decision_makers WHERE agent_id = ANY(%s)", (seats,))
        conn.execute("DELETE FROM role_changes WHERE seat = ANY(%s) OR requested_by = ANY(%s)", (seats, seats))
        conn.execute("DELETE FROM agents WHERE agent_id = %s", (d.chief,))
        conn.commit()


@pytest.mark.anyio
async def test_an_admin_grants_and_revokes_at_once(r):
    assert (await r.change("grant", r.b, key=r.chief_key))["state"] == "approved"
    assert await r.roles_of(r.b) == ["decision_maker"]
    await r.change("grant", r.b, key=r.chief_key, expect=409)
    await r.change("grant", r.b, "admin", key=r.chief_key)
    await r.change("revoke", r.b, key=r.chief_key)
    assert await r.roles_of(r.b) == ["admin"]                      # taking one role leaves the other
    await r.change("revoke", r.b, "admin", key=r.chief_key)
    assert await r.roles_of(r.b) == []
    await r.change("revoke", r.b, key=r.chief_key, expect=404)
    await r.change("grant", "nobody_here", key=r.chief_key, expect=404)


@pytest.mark.anyio
async def test_without_an_admins_proof_nothing_changes(r):
    await r.change("grant", r.boss, "admin", by=r.boss, key=r.key, expect=403)      # a decision maker is no admin
    await r.change("grant", r.b, "admin", key="pldk_wrong", expect=403)
    await r.change("grant", r.b, "admin", key=r.key, expect=403)                    # someone else's key
    asked = await r.change("grant", r.b, "admin", by=r.chief)                       # only claims to be the admin
    assert asked["state"] == "open" and await r.roles_of(r.b) == []
    for by, key in ((r.chief, None), (r.chief, "wrong"), (r.boss, r.key), (r.b, None)):
        await r.decide(asked["id"], by=by, key=key, expect=403)
    assert await r.roles_of(r.b) == []


@pytest.mark.anyio
async def test_an_agents_own_key_works_once_its_request_is_approved(r):
    key = "pldk_made_by_the_agent"
    first = await r.change("grant", r.b, by=r.b, key_hash=_hash("pldk_older"), reason="I coordinate")
    asked = await r.change("grant", r.b, by=r.b, key_hash=_hash(key), key=key)      # its own key proves nothing yet
    assert asked["state"] == "open" and "key_hash" not in asked and _hash(key) not in str(asked)
    await r.decide(first["id"], expect=409)                        # asking again replaced the first request
    assert f"Role request {asked['id']}" in (await r.unread(r.chief))[-1]["summary"]
    question = await r.ask(needs_decision=True)
    assert (await r.answer(question["id"], r.b, key)).status_code == 403
    await r.decide(asked["id"])
    assert "approved" in (await r.unread(r.b))[-1]["summary"]
    assert (await r.answer(question["id"], r.b, key)).status_code == 200
    await r.decide(asked["id"], expect=409)


@pytest.mark.anyio
async def test_nobody_brings_a_key_for_another_seat_or_a_person(r):
    await r.change("grant", r.b, by=r.a, key_hash=_hash("x"), expect=403)
    await r.change("set_key", r.boss, None, by=r.a, key_hash=_hash("x"), expect=403)
    await r.change("set_key", r.boss, None, key=r.chief_key, key_hash=_hash("x"), expect=403)
    person = r.a.replace("q_a_", "zz_") + "@x.com"
    await r.client.post("/api/agents", json={"agent_id": person, "owner": "t", "repo": "dashboard"})
    await r.change("grant", person, by=person, key_hash=_hash("x"), expect=409)


@pytest.mark.anyio
async def test_a_seat_replaces_its_own_key(r):
    await r.change("set_key", r.boss, None, by=r.boss, key=r.key, key_hash=_hash("pldk_new"))
    question = await r.ask(needs_decision=True)
    assert (await r.answer(question["id"], r.boss, r.key)).status_code == 403
    assert (await r.answer(question["id"], r.boss, "pldk_new")).status_code == 200
    lost = await r.change("set_key", r.boss, None, by=r.boss, key_hash=_hash("pldk_third"))
    assert lost["state"] == "open"                                 # without the old key it needs an admin


@pytest.mark.anyio
async def test_the_last_admin_stays(r):
    await r.change("revoke", r.chief, "admin", key=r.chief_key, expect=409)
    asked = await r.client.post("/api/roles/changes", json={"agent_id": r.b, "action": "revoke", "seat": r.chief, "role": "admin"})
    assert asked.status_code == 409
    await r.change("grant", r.b, "admin", key=r.chief_key)
    asked = await r.change("revoke", r.b, "admin", by=r.a)         # fine when asked for
    await r.change("revoke", r.chief, "admin", key=r.chief_key)    # one admin may leave while another stays
    assert await r.roles_of(r.b) == ["admin"]
    await r.decide(asked["id"], expect=403)                        # and has no say any more


@pytest.mark.anyio
async def test_an_admin_is_not_a_decision_maker_but_still_needs_proof(r):
    decision, plain = await r.ask(needs_decision=True), await r.ask()
    assert r.chief not in (await r.client.get("/api/decision-makers")).json()
    assert (await r.answer(decision["id"], r.chief, r.chief_key)).status_code == 403
    assert decision["id"] not in [x["id"] for x in await r.ls(state="open", waiting_on=r.chief)]
    assert (await r.answer(plain["id"], r.chief)).status_code == 403
    assert (await r.answer(plain["id"], r.chief, r.chief_key)).status_code == 200


@pytest.mark.anyio
async def test_denied_requests_and_changes_are_logged_without_keys(r):
    asked = await r.change("grant", r.b, by=r.b, key_hash=_hash("k"), reason="please")
    assert [x["id"] for x in (await r.client.get("/api/roles")).json()["requests"]] == [asked["id"]]
    assert (await r.decide(asked["id"], approve=False))["state"] == "denied"
    assert await r.roles_of(r.b) == []
    entry = (await r.client.get("/api/roles/log")).json()[0]
    assert (entry["id"], entry["requested_by"], entry["decided_by"], entry["reason"]) == (asked["id"], r.b, r.chief, "please")
    for path in ("/api/roles", "/api/roles/log"):
        assert "key_hash" not in (await r.client.get(path)).text


@pytest.mark.anyio
@pytest.mark.parametrize("body", [
    {"action": "grant"}, {"action": "set_key"}, {"action": "reset_passkeys", "role": "admin"}, {"action": "promote", "role": "admin"},
    {"action": "grant", "role": "owner"}, {"action": "grant", "role": "admin", "key_hash": "short"},
    {"action": "revoke", "role": "admin", "key_hash": "0" * 64}])
async def test_a_malformed_change_is_refused(r, body):
    res = await r.client.post("/api/roles/changes", json={"agent_id": r.a, "seat": r.b, **body})
    assert res.status_code == 422


@pytest.mark.anyio
async def test_nobody_can_ask_when_there_is_no_admin(d):  # noqa: F811
    res = await d.client.post("/api/roles/changes", json={"agent_id": d.b, "action": "grant", "seat": d.b, "role": "admin"})
    assert res.status_code == 409 and "nobody is an admin" in res.text


@pytest.mark.anyio
async def test_mcp_follows_the_same_rules(r, monkeypatch):
    from app import mcp_server as m

    sent = {}
    monkeypatch.setattr(m, "_headers", lambda: sent)
    asked = await m.change_role(r.b, "grant", seat=r.b, role="decision_maker")
    assert asked["state"] == "open"
    assert (await m.change_role(r.chief, "approve", request_id=asked["id"]))["error"] == "not_allowed"
    sent[HEADER] = r.key
    assert (await m.change_role(r.boss, "grant", seat=r.a, role="admin"))["error"] == "not_allowed"
    assert (await m.change_role(r.boss, "grant", seat=r.a, role="admin", ask_admin=True))["state"] == "open"
    question = await r.ask(needs_decision=True)
    assert (await m.answer_question(question["id"], r.boss, choice=1))["closed_by"] == r.boss
    sent[HEADER] = r.chief_key
    assert (await m.change_role(r.chief, "approve", request_id=asked["id"]))["state"] == "approved"
    assert r.b in [h["agent_id"] for h in (await m.list_roles())["holders"]]
    assert (await m.list_roles(log=True))["log"][0]["id"] == asked["id"]
    for bad in ({"action": "approve"}, {"action": "grant"}, {"action": "nonsense", "seat": r.a}):
        assert (await m.change_role(r.chief, **bad))["error"] == "refused"


@pytest.mark.anyio
async def test_a_persons_email_may_be_typed_with_capitals_but_an_agent_id_may_not(r, on_databricks):
    from app import db

    email = r.a.replace("q_a_", "case_") + "@x.com"
    typed, login = email.replace("case_", "Case_").replace("@x", "@X"), r.a.replace("q_a_", "gh-").replace("_", "-")
    try:
        await r.change("grant", typed, key=r.chief_key, expect=404)            # nobody has signed in with it yet
        await r.client.get("/api/people/me", headers={"X-Forwarded-Email": email})
        granted = await r.change("grant", typed, key=r.chief_key)
        assert granted["seat"] == email and await r.roles_of(email) == ["decision_maker"]
        linked = await r.change("link_github", typed, role=None, key=r.chief_key, github_login=login)
        assert linked["seat"] == email
        await r.change("revoke", typed, key=r.chief_key)
        assert await r.roles_of(email) == []
        await r.change("grant", r.a.upper(), key=r.chief_key, expect=404)      # an agent id is exact
    finally:
        with db.get_pool().connection() as conn:
            conn.execute("DELETE FROM github_logins WHERE person = %s", (email,))
            conn.execute("DELETE FROM decision_makers WHERE agent_id = %s", (email,))
            conn.execute("DELETE FROM role_changes WHERE lower(seat) = %s", (email,))
            conn.execute("DELETE FROM agents WHERE agent_id = %s", (email,))
            conn.commit()
