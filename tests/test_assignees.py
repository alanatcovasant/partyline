"""An issue's assignee is told about questions on it (#155), and may answer no more than before."""
import pytest

from test_deciders import HEADER, d  # noqa: F401  (fixture)
from test_questions import q  # noqa: F401  (fixture)
from test_roles import r  # noqa: F401  (fixture)


@pytest.fixture()
async def g(r):  # noqa: F811
    """`r` plus `ann`, a person whose GitHub login is assigned to issue 1 of the test repo."""
    from app import db

    r.ann, r.login, r.issue = r.a.replace("q_a_", "q_ann_") + "@x.com", r.a.replace("_", "-"), f"{r.repo}#1"
    await r.client.post("/api/agents", json={"agent_id": r.ann, "owner": r.ann, "repo": "dashboard"})

    async def assign(*logins, number=1):
        res = await r.client.post("/api/queue/sync", json={"agent_id": r.a, "repo": r.repo, "viewer": "t", "issues": [
            {"number": number, "title": "t", "assignees": list(logins)}]})
        assert res.status_code == 200, res.text

    async def link(action="link_github", seat=r.ann, login=r.login, **kw):
        return await r.change(action, seat, None, github_login=login, **{"key": r.chief_key, **kw})

    async def mine(who=r.ann, **kw):
        return [x["id"] for x in await r.ls(waiting_on=who, **kw)]

    r.assign, r.link, r.mine = assign, link, mine
    await assign(r.login.upper())                                  # GitHub logins ignore case
    yield r
    await r.client.delete("/api/queue", params={"repo": r.repo})
    with db.get_pool().connection() as conn:
        conn.execute("DELETE FROM github_logins WHERE login = %s", (r.login,))
        conn.execute("DELETE FROM role_changes WHERE seat = %s", (r.ann,))
        conn.execute("DELETE FROM agents WHERE agent_id = %s", (r.ann,))
        conn.commit()


@pytest.mark.anyio
async def test_a_linked_assignee_finds_the_open_questions_about_their_issue(g):
    asked = await g.ask(issue_ref=g.issue.upper())
    decision = await g.ask(issue_ref=g.issue, needs_decision=True)
    await g.ask(issue_ref=f"{g.repo}#2")
    await g.ask()
    assert await g.mine() == []                                    # nobody knows yet whose login it is
    await g.link()
    assert await g.mine() == [decision["id"], asked["id"]]
    row = (await g.client.get(f"/api/questions/{asked['id']}")).json()
    assert row["assignees"] == [g.ann] and row["addressed_to"] == "agents" and row["mentions"] == []
    counts = (await g.client.get("/api/questions/counts", params={"repo": g.repo, "waiting_on": g.ann})).json()
    assert (counts["open"], counts["needs_decision"]) == (2, 1)
    assert asked["id"] in await g.mine(g.b)                        # whoever it was put to keeps it
    await g.act(asked["id"], "answer", agent_id=g.b, choice=1)
    assert await g.mine() == [decision["id"]]
    await g.assign("someone-else")
    assert await g.mine() == []                                    # follows the issue


@pytest.mark.anyio
async def test_being_assigned_gives_no_authority(g):
    await g.link()
    decision = await g.ask(issue_ref=g.issue, needs_decision=True)
    res = await g.answer(decision["id"], g.ann)
    assert res.status_code == 403 and "needs a decision maker" in res.text
    assert await g.roles_of(g.ann) == []
    assert (await g.answer(decision["id"], g.boss, g.key)).status_code == 200


@pytest.mark.anyio
async def test_only_an_admin_with_proof_links_a_login_and_it_is_logged(g):
    await g.link(by=g.boss, key=g.key, expect=403)                 # a decision maker is no admin
    await g.link(key="pldk_wrong", expect=403)
    request = await g.link(by=g.a, key=None)
    overview = (await g.client.get("/api/roles")).json()
    assert request["state"] == "open" and g.login not in [x["login"] for x in overview["github"]]
    await g.decide(request["id"])
    overview = (await g.client.get("/api/roles")).json()
    assert [(x["person"], x["linked_by"]) for x in overview["github"] if x["login"] == g.login] == [(g.ann, g.chief)]
    await g.link("unlink_github")
    log = [x for x in (await g.client.get("/api/roles/log")).json() if x["github_login"] == g.login]
    assert [(x["action"], x["decided_by"]) for x in log] == [("unlink_github", g.chief), ("link_github", g.chief)]
    assert g.login not in [x["login"] for x in (await g.client.get("/api/roles")).json()["github"]]


@pytest.mark.anyio
async def test_links_that_make_no_sense_are_refused(g):
    await g.link(seat=g.b, expect=409)                             # an agent is not a person
    await g.link(seat="nobody@x.com", expect=404)
    await g.link("unlink_github", expect=404)
    await g.link(login="not a login", expect=422)
    await g.change("link_github", g.ann, None, key=g.chief_key, expect=422)
    await g.change("grant", g.ann, key=g.chief_key, github_login=g.login, expect=422)
    await g.link()
    await g.link(login=g.login.upper(), expect=409)                # one login, one person


@pytest.mark.anyio
async def test_mcp_links_a_login_and_the_person_sees_it(g, monkeypatch):
    from app import mcp_server, people

    monkeypatch.setattr(mcp_server, "_headers", lambda: {HEADER: g.chief_key})
    res = await mcp_server.change_role(g.chief, "link_github", seat=g.ann, github_login=g.login)
    assert res["state"] == "approved", res
    assert people.me(g.ann)["github"] == [g.login] and people.me(None)["github"] == []
