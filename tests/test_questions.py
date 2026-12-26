"""Tracked questions (#136): every `question` message is an open item until it is answered or withdrawn."""
import asyncio
import json
from uuid import uuid4

import pytest


@pytest.fixture()
async def q(client):
    """Two registered agents and a throwaway zz/ repo, purged afterwards."""
    from app import db, questions

    sfx = uuid4().hex[:8]
    repo, a, b = f"zz/Q{sfx}", f"q_a_{sfx}", f"q_b_{sfx}"
    for ag in (a, b):
        await client.post("/api/agents", json={"agent_id": ag, "owner": "test", "repo": repo})

    async def ask(expect=200, **kw):
        body = {"agent_id": a, "question": "Ship it?", "options": ["Yes", "No"], "detail": "Two options", "recommendation": "Yes", "justification": "Tests pass",
                "recipient": b, "repo": repo, **kw}
        r = await client.post("/api/questions", json=body)
        assert r.status_code == expect, r.text
        return r.json()

    async def act(qid, verb, expect=200, **body):
        r = await client.post(f"/api/questions/{qid}/{verb}", json=body)
        assert r.status_code == expect, r.text
        return r.json()

    async def ls(**params):
        r = await client.get("/api/questions", params={"repo": repo, **params})
        assert r.status_code == 200, r.text
        return r.json()

    async def unread(agent):
        return (await client.get(f"/api/agents/{agent}/unread", params={"only_for_me": True})).json()

    yield type("Q", (), dict(client=client, repo=repo, a=a, b=b, ask=staticmethod(ask), act=staticmethod(act),
                             ls=staticmethod(ls), unread=staticmethod(unread)))
    questions.purge_test_repo(repo)
    with db.get_pool().connection() as conn:
        conn.execute("DELETE FROM agents WHERE agent_id = ANY(%s)", ([a, b],))
        conn.commit()


@pytest.mark.anyio
async def test_a_question_posted_by_an_existing_route_is_tracked_and_warned_about(q):
    from app import mcp_server

    r = await q.client.post("/api/messages", json={"agent_id": q.a, "message_type": "question", "recipient": q.b,
                                                   "repo": q.repo, "issue_ref": "o/r#1", "payload": "Which port?"})
    rest = r.json()
    assert any("no options or recommendation or justification" in w for w in rest["delivery_warnings"])
    mcp = await mcp_server.post_message(q.a, "question", q.b, q.repo, summary="Which host?", payload="It is unclear")
    await q.client.post("/api/messages", json={"agent_id": q.a, "message_type": "status", "repo": q.repo, "payload": "hi"})
    got = await q.ls()
    assert [(x["id"], x["state"], x["question"], x["detail"]) for x in got] == [
        (rest["id"], "open", "Which port?", None), (mcp["id"], "open", "Which host?", "It is unclear")]
    assert got[0]["asker"] == q.a and got[0]["waiting_on"] == q.b and got[0]["issue_ref"] == "o/r#1"


@pytest.mark.anyio
async def test_the_recommendation_reaches_the_reader_and_is_stored_apart_from_the_detail(q):
    out = await q.ask()
    assert not [w for w in out["warnings"] if "tracked" in w] and out["detail"] == "Two options"
    assert (out["recommendation"], out["justification"]) == ("Yes", "Tests pass")
    msg = (await q.unread(q.b))[-1]
    assert msg["id"] == out["id"] and msg["message_type"] == "question"
    full = (await q.client.get(f"/api/conversations/{out['conversation_id']}")).json()[0]
    assert full["payload"] == "Two options\n\nOptions: \n1. Yes\n2. No\nRecommendation: Yes\nBecause: Tests pass"


@pytest.mark.anyio
async def test_answering_closes_it_and_tells_the_asker_in_the_thread(q):
    asked = await q.ask()
    out = await q.act(asked["id"], "answer", agent_id=q.b, answer="  Yes, go  ")
    assert (out["state"], out["answer"], out["closed_by"]) == ("answered", "Yes, go", q.b) and out["closed_at"]
    note = (await q.unread(q.a))[-1]
    assert note["id"] == out["answer_message_id"] and note["reply_to_id"] == asked["id"]
    assert note["conversation_id"] == asked["conversation_id"] and "Answer to question" in note["summary"]
    assert out["reply_count"] == 0                     # the answer itself is not counted as a discussion reply


@pytest.mark.anyio
async def test_a_reply_is_counted_but_does_not_close_the_question(q):
    asked = await q.ask()
    await q.client.post("/api/messages", json={"agent_id": q.b, "message_type": "question", "recipient": q.a, "repo": q.repo,
                                               "payload": "Which branch?", "reply_to_id": asked["id"]})
    got = (await q.client.get(f"/api/questions/{asked['id']}")).json()
    assert got["state"] == "open" and got["reply_count"] == 1


@pytest.mark.anyio
async def test_refusals(q):
    asked = await q.ask()
    await q.act(asked["id"], "answer", 422, agent_id=q.b, answer="   ")
    await q.act(asked["id"], "withdraw", 403, agent_id=q.b)
    await q.act(9_000_000_000, "answer", 404, agent_id=q.b, answer="x")
    assert (await q.client.get("/api/questions/9000000000")).status_code == 404
    assert (await q.client.get("/api/questions", params={"state": "nope"})).status_code == 422
    await q.ask(422, question=" ")
    refused = await q.ask(400, recipient=q.b + "x")
    assert refused["detail"]["error"] == "unknown_recipient"
    assert [x["state"] for x in await q.ls()] == ["open"]     # none of the refusals changed or added anything

    await q.act(asked["id"], "answer", agent_id=q.b, answer="first")
    before = len(await q.unread(q.a))
    again = await q.act(asked["id"], "answer", 409, agent_id=q.b, answer="second")
    assert q.b in again["detail"]
    await q.act(asked["id"], "withdraw", 409, agent_id=q.a)
    assert len(await q.unread(q.a)) == before                 # a refused answer notifies nobody
    assert (await q.ls())[0]["answer"] == "first"
    assert (await q.client.delete("/api/questions", params={"repo": "covasant/Aura"})).status_code == 409


@pytest.mark.anyio
async def test_of_two_simultaneous_answers_exactly_one_wins(q):
    asked = await q.ask()
    rs = await asyncio.gather(*(q.client.post(f"/api/questions/{asked['id']}/answer", json={"agent_id": q.b, "answer": f"a{i}"})
                                for i in range(6)))
    assert sorted(r.status_code for r in rs) == [200] + [409] * 5
    assert len([m for m in await q.unread(q.a) if m["reply_to_id"] == asked["id"]]) == 1


@pytest.mark.anyio
async def test_withdrawing_tells_whoever_was_asked(q):
    asked = await q.ask()
    out = await q.act(asked["id"], "withdraw", agent_id=q.a, reason="found it")
    assert (out["state"], out["withdraw_reason"], out["closed_by"]) == ("withdrawn", "found it", q.a)
    note = (await q.unread(q.b))[-1]
    assert "Withdrawn" in note["summary"] and note["reply_to_id"] == asked["id"]
    to_line = await q.ask(recipient=None)
    assert (await q.act(to_line["id"], "withdraw", agent_id=q.a))["state"] == "withdrawn"


@pytest.mark.anyio
async def test_filters_order_and_counts(q):
    one = await q.ask(question="alpha 100% sure?", issue_ref="O/R#5")
    two = await q.ask(question="beta", recipient=None, mentions=[q.b])
    three = await q.ask(question="gamma", recipient=None)
    await q.act(one["id"], "answer", agent_id=q.b, answer="zebra")
    ids = lambda rows: [r["id"] for r in rows]  # noqa: E731
    assert ids(await q.ls()) == [two["id"], three["id"], one["id"]]     # open oldest first, then closed
    assert ids(await q.ls(state="open", waiting_on=q.b)) == [two["id"], three["id"]]  # a mention counts as being asked
    assert ids(await q.ls(issue_ref="o/r#5")) == ids(await q.ls(q="ZEBRA")) == ids(await q.ls(q="100%")) == [one["id"]]
    assert ids(await q.ls(q="1%s")) == []                                # % is literal, not a wildcard
    assert ids(await q.ls(limit=1, offset=1)) == [three["id"]] and await q.ls(asked_by=q.b) == []
    counts = (await q.client.get("/api/questions/counts", params={"repo": q.repo})).json()
    assert counts.pop("oldest_open_at")[:19] == two["created_at"][:19]
    assert counts == {"open": 2, "answered": 1, "withdrawn": 0, "needs_decision": 0}


@pytest.mark.anyio
async def test_an_archived_question_can_still_be_answered_in_its_thread(q):
    from app import db

    asked = await q.ask()
    with db.get_pool().connection() as conn:  # what the retention job does, for this one message
        conn.execute("INSERT INTO messages_archive SELECT * FROM messages WHERE id = %s", (asked["id"],))
        conn.execute("DELETE FROM messages WHERE id = %s", (asked["id"],))
        conn.commit()
    assert [x["state"] for x in await q.ls()] == ["open"]
    out = await q.act(asked["id"], "answer", agent_id=q.b, answer="still yes")
    note = (await q.unread(q.a))[-1]
    assert out["state"] == "answered" and note["conversation_id"] == asked["conversation_id"]
    assert note["reply_to_id"] is None


@pytest.mark.anyio
@pytest.mark.parametrize("text", ["x" * 20000, "line\n" * 4000, "é" * 20000, '"' * 20000])
async def test_a_long_answer_is_stored_whole_and_does_not_break_the_push(q, text):
    asked = await q.ask(question="q" * 1000)
    out = await q.act(asked["id"], "answer", agent_id=q.b, answer=text)
    assert out["answer"] == text.strip()


def test_notification_is_only_shortened_when_it_has_to_be():
    from app.db import _notify_json

    small = {"id": 1, "summary": "s", "payload": "p" * 100}
    assert json.loads(_notify_json(small)) == small
    big = json.loads(_notify_json({"id": 1, "summary": "s" * 1000, "payload": "é" * 7000}))
    assert big["summary"] == "s" * 1000 and 0 < len(big["payload"]) < 7000


@pytest.mark.anyio
async def test_mcp_tools_cover_the_lifecycle_and_return_refusals_as_data(q):
    from app import mcp_server as m

    names = {t.name for t in await m.mcp.list_tools()}
    assert {"ask_question", "list_questions", "get_question", "answer_question", "withdraw_question"} <= names
    asked = await m.ask_question(q.a, "Ship?", ["Yes", "No"], "Yes", "Green", "All checks ran", recipient=q.b, repo=q.repo)
    assert [x["id"] for x in await m.list_questions(state="open", waiting_on=q.b)] == [asked["id"]]
    assert (await m.withdraw_question(asked["id"], q.b))["error"] == "not_allowed"
    assert (await m.answer_question(asked["id"], q.b, " "))["error"] == "refused"
    assert (await m.answer_question(asked["id"], q.b, "Yes"))["state"] == "answered"
    assert (await m.answer_question(asked["id"], q.b, "Yes"))["error"] == "refused"
    assert (await m.get_question(9_000_000_000))["error"] == "not_found"
    assert (await m.ask_question(q.a, "Hi?", ["a", "b"], "a", "why", "ctx", recipient=q.b + "x"))["error"] == "unknown_recipient"
    refused = await m.ask_question(q.a, "Hi?")
    assert refused["error"] == "refused" and "2 to 6 different options" in refused["message"]
