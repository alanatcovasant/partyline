"""Decision makers (#140): only their seat, proven by its key, can answer a question that needs a decision."""
import json
import subprocess
import sys

import pytest

from test_questions import q  # noqa: F401  (fixture)

HEADER = "X-Partyline-Decision-Key"


@pytest.fixture()
async def d(q):  # noqa: F811
    """`q` plus a third seat, `boss`, that holds the role; other seats' roles in this database are left alone."""
    from app import db, deciders

    q.boss = q.a.replace("q_a_", "q_boss_")
    await q.client.post("/api/agents", json={"agent_id": q.boss, "owner": "test", "repo": q.repo})
    with db.get_pool().connection() as conn:
        q.key = deciders.grant(conn, q.boss)
        conn.commit()

    async def answer(qid, agent, key=None, **body):
        return await q.client.post(f"/api/questions/{qid}/answer", json={"agent_id": agent, **(body or {"choice": 1})},
                                   headers={HEADER: key} if key else {})

    q.answer = answer
    yield q
    with db.get_pool().connection() as conn:
        conn.execute("DELETE FROM decision_makers WHERE agent_id = ANY(%s)", ([q.a, q.b, q.boss],))
        conn.execute("DELETE FROM agents WHERE agent_id = %s", (q.boss,))
        conn.commit()


@pytest.mark.anyio
async def test_only_a_decision_maker_with_its_key_can_answer_a_decision(d):
    from app import db, deciders

    with db.get_pool().connection() as conn:
        other_key = deciders.grant(conn, d.a)
        conn.commit()
    asked = await d.ask(needs_decision=True)                 # put to b by name, who still may not decide
    for agent, key in ((d.b, None), (d.b, d.key), (d.boss, None), (d.boss, "wrong"), (d.boss, other_key)):
        r = await d.answer(asked["id"], agent, key)
        assert r.status_code == 403, (agent, key, r.text)
        assert d.key not in r.text
    assert [x["state"] for x in await d.ls()] == ["open"]
    r = await d.answer(asked["id"], d.boss, d.key)
    assert r.status_code == 200 and (r.json()["answer"], r.json()["closed_by"]) == ("Yes", d.boss)


@pytest.mark.anyio
async def test_an_ordinary_answer_in_a_decision_makers_name_needs_the_key_too(d):
    asked = await d.ask()
    assert (await d.answer(asked["id"], d.boss)).status_code == 403
    assert (await d.answer(asked["id"], d.b)).status_code == 200          # others answer ordinary questions as before
    second = await d.ask()
    assert (await d.answer(second["id"], d.boss, d.key)).status_code == 200


@pytest.mark.anyio
async def test_revoking_and_regranting_take_effect_at_once(d):
    from app import db, deciders

    asked = await d.ask(needs_decision=True)
    with db.get_pool().connection() as conn:
        new = deciders.grant(conn, d.boss)
        conn.commit()
    assert (await d.answer(asked["id"], d.boss, d.key)).status_code == 403     # the old key died with the regrant
    with db.get_pool().connection() as conn:
        assert deciders.revoke(conn, d.boss) and not deciders.revoke(conn, d.boss)
        conn.commit()
    assert (await d.answer(asked["id"], d.boss, new)).status_code == 403


@pytest.mark.anyio
async def test_the_key_is_stored_only_as_a_hash_and_never_listed(d):
    from app import db

    with db.get_pool().connection() as conn:
        row = conn.execute("SELECT * FROM decision_makers WHERE agent_id = %s", (d.boss,)).fetchone()
    assert d.key not in str(row) and len(row["key_hash"]) == 64
    listed = (await d.client.get("/api/decision-makers")).json()
    assert d.boss in listed and all(isinstance(x, str) for x in listed)


@pytest.mark.anyio
async def test_a_decision_reaches_every_decision_maker_unless_one_is_named(d):
    from app import db, deciders

    asked = await d.ask(needs_decision=True, recipient=None)
    assert (await d.unread(d.boss))[-1]["id"] == asked["id"]
    assert "Needs a decision" in (await d.client.get(f"/api/conversations/{asked['conversation_id']}")).json()[0]["payload"]
    with db.get_pool().connection() as conn:
        deciders.grant(conn, d.b)
        conn.commit()
    named = await d.ask(needs_decision=True, recipient=d.b)
    assert d.boss not in named["mentions"]
    ids = [x["id"] for x in await d.ls(state="open", waiting_on=d.boss)]
    assert ids == [asked["id"], named["id"]]                               # but any of them can still pick it up


@pytest.mark.anyio
async def test_waiting_on_me_includes_what_i_could_pick_up_and_nothing_i_could_not(d):
    anyone = await d.ask(recipient=None)
    mine = await d.ask()
    decision = await d.ask(needs_decision=True, recipient=None)
    ids = lambda rows: [r["id"] for r in rows]  # noqa: E731
    assert ids(await d.ls(state="open", waiting_on=d.b)) == [mine["id"], anyone["id"]]    # put to me first
    assert ids(await d.ls(state="open", waiting_on=d.a)) == []                            # not my own questions
    assert ids(await d.ls(state="open", waiting_on=d.boss)) == [decision["id"], anyone["id"]]
    assert {r["id"]: r["addressed_to"] for r in await d.ls()} == {
        anyone["id"]: "anyone", mine["id"]: "agents", decision["id"]: "decision_makers"}
    assert ids(await d.ls(needs_decision=True)) == [decision["id"]]
    n = (await d.client.get("/api/questions/counts", params={"repo": d.repo, "waiting_on": d.boss})).json()
    assert (n["open"], n["needs_decision"]) == (2, 1)
    await d.act(anyone["id"], "answer", agent_id=d.b, choice=1)
    assert ids(await d.ls(waiting_on=d.b)) == [mine["id"]]                 # closed ones to nobody are not "mine"


@pytest.mark.anyio
@pytest.mark.parametrize("change,reason", [
    ({"options": []}, "2 to 6 different options"), ({"options": ["Yes"]}, "2 to 6 different options"),
    ({"options": ["Yes", "yes"]}, "2 to 6 different options"), ({"options": [str(i) for i in range(7)]}, "2 to 6 different"),
    ({"detail": " "}, "context"), ({"recommendation": None}, "recommend"), ({"justification": ""}, "why you recommend"),
    ({"recommendation": "Maybe"}, "one of the options"), ({"recommendation": "3"}, "one of the options"),
    ({"recommendation": "²"}, "one of the options"),
])
async def test_an_incomplete_question_is_refused_with_the_reason(q, change, reason):  # noqa: F811
    assert reason in (await q.ask(422, **change))["detail"][0]["msg"]
    assert await q.ls() == []


@pytest.mark.anyio
async def test_choosing_an_option(q):  # noqa: F811
    asked = await q.ask(options=["8080", "2"], recommendation="2")
    assert asked["recommendation"] == "2"                                  # an option's text wins over its number
    assert (await q.ask(recommendation="2"))["recommendation"] == "No"
    await q.act(asked["id"], "answer", 409, agent_id=q.b, choice=3)
    await q.act(asked["id"], "answer", 422, agent_id=q.b, choice=0)
    await q.act(asked["id"], "answer", 422, agent_id=q.b)
    out = await q.act(asked["id"], "answer", agent_id=q.b, choice=1, answer="behind the proxy")
    assert out["answer"] == "8080\n\nbehind the proxy"
    assert (await q.unread(q.a))[-1]["id"] == out["answer_message_id"]


@pytest.mark.anyio
@pytest.mark.parametrize("metadata", [
    {"needs_decision": True}, {"needs_decision": True, "options": "ab", "recommendation": "a", "justification": "j"},
    {"needs_decision": True, "options": [1, None], "recommendation": 1, "justification": "j"},
    {"needs_decision": "yes", "options": ["a", "b"], "recommendation": "a", "justification": "j"},
])
async def test_a_plain_message_cannot_claim_a_decision_without_a_complete_question(d, metadata):
    r = await d.client.post("/api/messages", json={"agent_id": d.a, "message_type": "question", "repo": d.repo,
                                                   "payload": "Hm?", "metadata": metadata})
    assert r.status_code == 200, r.text
    assert [(x["needs_decision"], x["mentions"]) for x in await d.ls()] == [(False, [])]


def _script(*argv, cwd):
    return subprocess.run([sys.executable, str(cwd / "scripts/decision_makers.py"), *argv], capture_output=True, text=True)


@pytest.mark.anyio
async def test_the_admin_script_saves_the_key_in_the_right_clone_without_printing_it(d, tmp_path, monkeypatch):
    import os
    import pathlib

    from app import db

    root = pathlib.Path(__file__).resolve().parent.parent
    monkeypatch.setenv("PARTYLINE_PG_CONNINFO", " ".join(
        f"{k}={os.environ[v]}" for k, v in (("host", "PGHOST"), ("port", "PGPORT"), ("dbname", "PGDATABASE"),
                                            ("user", "PGUSER"), ("password", "PGPASSWORD")) if os.environ.get(v)))
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    config = tmp_path / ".partyline" / "config.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"agentId": d.b, "url": "http://x"}))
    exposed = _script("grant", d.b, "--clone", str(tmp_path), cwd=root)
    assert exposed.returncode and "not ignored by git" in exposed.stderr
    (tmp_path / ".gitignore").write_text(".partyline/\n")
    wrong = _script("grant", d.a, "--clone", str(tmp_path), cwd=root)
    assert wrong.returncode and "belongs to" in wrong.stderr
    assert _script("grant", d.b + "_typo", cwd=root).returncode
    with db.get_pool().connection() as conn:
        assert not conn.execute("SELECT 1 FROM decision_makers WHERE agent_id = ANY(%s)", ([d.a, d.b],)).fetchall()

    ok = _script("grant", d.b, "--clone", str(tmp_path), cwd=root)
    saved = json.loads(config.read_text())
    assert ok.returncode == 0, ok.stderr
    assert saved["url"] == "http://x" and saved["decisionKey"] not in ok.stdout + ok.stderr
    asked = await d.ask(needs_decision=True)
    assert (await d.answer(asked["id"], d.b, saved["decisionKey"])).status_code == 200
    assert _script("revoke", d.b, cwd=root).returncode == 0 and _script("revoke", d.b, cwd=root).returncode == 1
