import asyncio
from uuid import uuid4

import pytest

from app.workq import excluded_by, parse_labels


def test_labels_carry_priority_points_severity_and_cluster():
    f = parse_labels(["bug", "P2", "sp-5", "cluster:Bundle-Environments"])
    assert (f["priority"], f["points"], f["band"], f["cluster"]) == ("P2", 5, 2, "bundle-environments")
    # an explicit P label outranks a band derived from severity; the highest of several P labels wins
    assert parse_labels(["P3", "P1", "severity:S1", "effort:3"])["band"] == 1
    assert parse_labels(["severity:S2", "sp-8"])["band"] == 1
    # NEGATIVE: a non-Fibonacci estimate and an unknown priority are not triage
    f = parse_labels(["sp-4", "P7", "priority-high"])
    assert f["points"] is None and f["band"] is None
    assert parse_labels(["partyline:claimed"])["claim_label"] is True
    assert parse_labels([])["claim_label"] is False


@pytest.fixture()
async def line(client):
    """A throwaway repo `zz/q<sfx>` and two registered agents; everything is purged afterwards."""
    from app import db, workq

    sfx = uuid4().hex[:8]
    repo = f"zz/q{sfx}"
    sprint_no = 88000000 + int(sfx[:4], 16)  # a private sprint, far above any real one
    ag = {k: f"wq_{k}_{sfx}" for k in "ab"}
    for a in ag.values():
        await client.post("/api/agents", json={"agent_id": a, "owner": "test", "repo": f"q{sfx}"})

    async def sync(issues, complete=False, viewer="me", expect=200, **extra):
        r = await client.post("/api/queue/sync", json={"agent_id": ag["a"], "repo": repo, "viewer": viewer,
                                                       "issues": issues, "complete": complete, **extra})
        assert r.status_code == expect, r.text
        return r.json()

    def iss(n, labels=(), assignees=(), state="open", created="2026-11-0%dT00:00:00Z"):
        return {"number": n, "title": f"issue {n}", "labels": list(labels), "assignees": list(assignees),
                "state": state, "created_at": created % (n % 9 + 1)}

    async def states():
        rows = (await client.get("/api/queue", params={"repo": repo})).json()
        return {r["source_ref"].split("#")[1]: r["state"] for r in rows}

    yield type("L", (), dict(client=client, repo=repo, ag=ag, sync=staticmethod(sync), iss=staticmethod(iss),
                             states=staticmethod(states), sprint=sprint_no))
    workq.purge_test_repo(repo)
    with db.get_pool().connection() as conn:
        conn.execute("DELETE FROM claims WHERE agent_id = ANY(%s)", (list(ag.values()),))
        # pull journaling writes sprint rows: the test sprint cascades, and `touched` enrollments on other
        # sprints (an unscoped pull records a claim on whatever sprint is current) are removed by repo
        conn.execute("DELETE FROM sprint_events WHERE repo = %s", (repo,))
        conn.execute("DELETE FROM sprint_items WHERE repo = %s", (repo,))
        conn.execute("DELETE FROM sprints WHERE sprint_number = %s", (sprint_no,))
        conn.commit()


@pytest.mark.anyio
async def test_triage_gate_order_and_atomic_pull(line):
    c, a, b = line.client, line.ag["a"], line.ag["b"]
    r = await line.sync([
        line.iss(1, ["P2", "sp-3"]), line.iss(2, ["P0", "sp-8"]), line.iss(3, ["P0", "sp-2"]),
        line.iss(4, ["bug"]),                       # untriaged: no band, no points
        line.iss(5, ["P1"]),                        # untriaged: no points
        line.iss(6, ["P1", "sp-1"], assignees=["bob"]),   # assigned to someone else: external
        line.iss(7, ["P1", "sp-1"], assignees=["me"]),    # assigned to the acting account: ordinary
    ])
    assert r["added"] == 7
    assert await line.states() == {"1": "ready", "2": "ready", "3": "ready", "4": "untriaged", "5": "untriaged",
                                   "6": "external", "7": "ready"}
    # a re-sync updates in place
    assert (await line.sync([line.iss(1, ["P2", "sp-3"])]))["updated"] == 1

    # POSITIVE: the band orders first (P0 before P1 before P2), then smaller points first
    got = []
    for who in (a, b, a, b):
        r = await c.post("/api/queue/next", json={"agent_id": who, "queue": line.repo})
        assert r.status_code == 200, r.text
        got.append(r.json())
    # a resumes its own first item instead of taking another; b likewise
    assert [g["source_ref"].split("#")[1] for g in got] == ["3", "2", "3", "2"]
    assert [g["resumed"] for g in got] == [False, False, True, True]
    assert {g["claimed_by"] for g in got} == {a, b}
    # NEGATIVE: untriaged and externally claimed items were never handed out
    st = await line.states()
    assert st["4"] == "untriaged" and st["5"] == "untriaged" and st["6"] == "external"
    assert st["3"] == st["2"] == "claimed"
    # POSITIVE: releasing returns the item to the pool for the other seat
    assert (await c.post("/api/queue/release", json={"agent_id": a, "issue_ref": f"{line.repo}#3"})).json()["released"]
    # NEGATIVE: a non-holder cannot release
    assert not (await c.post("/api/queue/release", json={"agent_id": a, "issue_ref": f"{line.repo}#2"})).json()["released"]
    assert (await line.states())["3"] == "ready"
    # DRAIN: pulling until empty hands out exactly the ready items (3 released, 1 and 7), never the
    # untriaged (4, 5) or the externally claimed (6); 2 is still held by b
    drained = []
    for i in range(6):
        d = f"wq_d{i}_{line.repo[-8:]}"
        await c.post("/api/agents", json={"agent_id": d, "owner": "test", "repo": line.repo.split("/")[1]})
        r = await c.post("/api/queue/next", json={"agent_id": d, "queue": line.repo})
        if r.status_code == 404:
            break
        drained.append(r.json()["source_ref"].split("#")[1])
    assert sorted(drained) == ["1", "3", "7"] and r.status_code == 404


@pytest.mark.anyio
async def test_concurrent_pulls_never_hand_out_the_same_item(line):
    await line.sync([line.iss(n, ["P1", "sp-2"]) for n in range(1, 5)])
    agents = [f"wq_c{i}_{uuid4().hex[:6]}" for i in range(4)]
    for g in agents:
        await line.client.post("/api/agents", json={"agent_id": g, "owner": "test", "repo": line.repo.split("/")[1]})
    try:
        rs = await asyncio.gather(*[line.client.post("/api/queue/next", json={"agent_id": g, "queue": line.repo})
                                    for g in agents])
        refs = [r.json()["source_ref"] for r in rs if r.status_code == 200]
        assert len(refs) == 4 and len(set(refs)) == 4
        # NEGATIVE: the queue is now empty for a fifth seat
        r = await line.client.post("/api/queue/next", json={"agent_id": line.ag["a"], "queue": line.repo})
        assert r.status_code == 404
    finally:
        from app import db

        with db.get_pool().connection() as conn:
            conn.execute("DELETE FROM claims WHERE agent_id = ANY(%s)", (agents,))
            conn.commit()


@pytest.mark.anyio
async def test_scope_direct_claims_and_closed_upstream(line):
    c, a, b = line.client, line.ag["a"], line.ag["b"]
    await line.sync([line.iss(1, ["P1", "sp-1"]), line.iss(2, ["P1", "sp-1"])])
    # NEGATIVE: an agent whose own repo is a different one is never handed this repo's work by default
    stranger = f"wq_s_{uuid4().hex[:6]}"
    await c.post("/api/agents", json={"agent_id": stranger, "owner": "test", "repo": "elsewhere"})
    assert (await c.post("/api/queue/next", json={"agent_id": stranger})).status_code == 404
    # POSITIVE: a direct claim by name takes the item out of the queue, with no queue-side step
    r = await c.post("/api/claims/work-item", json={"agent_id": b, "repo": line.repo, "work_item": f"issue:{line.repo}#1",
                                                    "paths": []})
    assert r.json()["acquired"]
    assert (await line.states())["1"] == "claimed"
    got = await c.post("/api/queue/next", json={"agent_id": a})   # default scope = a's own repo (q<sfx>)
    assert got.json()["source_ref"].endswith("#2")
    # a full sync that omits #2 closes it upstream; the audit reports it as still held
    await line.sync([line.iss(1, ["P1", "sp-1"])], complete=True)
    assert (await line.states())["2"] == "closed"
    audit = (await c.get("/api/queue/audit", params={"repo": line.repo})).json()
    assert [x["source_ref"] for x in audit["closed_upstream_while_claimed"]] == [f"{line.repo}#2"]
    # NEGATIVE: a partial sync (complete=false) never closes anything
    await line.sync([line.iss(1, ["P1", "sp-1"])], complete=False)
    assert (await line.states())["1"] == "claimed"
    # NEGATIVE: only zz/ repos can be purged
    assert (await c.delete("/api/queue", params={"repo": "covasant/Aura"})).status_code == 409
    # untriaged + label-without-claim are audited
    await line.sync([line.iss(9, ["bug"]), line.iss(10, ["P1", "sp-1", "partyline:claimed"])])
    audit = (await c.get("/api/queue/audit", params={"repo": line.repo})).json()
    assert f"{line.repo}#9" in [x["source_ref"] for x in audit["untriaged"]]
    assert f"{line.repo}#10" in [x["source_ref"] for x in audit["label_without_live_claim"]]


def test_exclusion_labels_are_matched_case_insensitively_and_ordinary_labels_are_not():
    assert excluded_by(["bug", "Epic"]) == "Epic"
    assert excluded_by(["pending-deploy"]) == "pending-deploy"
    assert excluded_by(["bug", "enhancement", "P1", "sp-3", "validation-failed"]) is None


@pytest.mark.anyio
async def test_excluded_work_is_never_handed_out_but_is_audited(line):
    c = line.client
    await line.sync([line.iss(1, ["P0", "sp-1", "epic"]), line.iss(2, ["P0", "sp-1", "question"]),
                     line.iss(3, ["P2", "sp-5"])])
    assert await line.states() == {"1": "excluded", "2": "excluded", "3": "ready"}
    got = await c.post("/api/queue/next", json={"agent_id": line.ag["a"], "queue": line.repo})
    assert got.json()["source_ref"].endswith("#3")      # the P0 items are skipped, not the P2 one chosen by accident
    assert (await c.post("/api/queue/next", json={"agent_id": line.ag["b"], "queue": line.repo})).status_code == 404
    audit = (await c.get("/api/queue/audit", params={"repo": line.repo})).json()
    assert {x["source_ref"].split("#")[1]: x["excluded_by"] for x in audit["excluded"]} == {"1": "epic", "2": "question"}
    # removing the label in GitHub puts it back in the queue at its band at the next sync
    await line.sync([line.iss(1, ["P0", "sp-1"]), line.iss(2, ["P0", "sp-1", "question"]), line.iss(3, ["P2", "sp-5"])])
    assert (await line.states())["1"] == "ready"


@pytest.mark.anyio
async def test_a_second_operator_cannot_flip_the_external_claims(line):
    issues = [line.iss(1, ["P1", "sp-1"], assignees=["alan"]), line.iss(2, ["P1", "sp-1"])]
    await line.sync(issues, viewer="alan")
    assert (await line.states())["1"] == "ready"        # assigned to the operator: ordinary work
    # NEGATIVE: another login syncing the same repo would make #1 look claimed by "alan", so it is refused
    r = await line.sync(issues, viewer="someone-else", expect=409)
    assert "operator alan" in r["detail"] and "--change-operator" in r["detail"]
    assert (await line.states())["1"] == "ready"        # nothing was written by the refused sync
    # NEGATIVE: an unknown operator is refused rather than treating every assignee as a claim
    r = await line.client.post("/api/queue/sync", json={"agent_id": line.ag["a"], "repo": line.repo, "issues": issues})
    assert r.status_code == 409 and "operator login is unknown" in r.json()["detail"]
    # POSITIVE: switching operator is possible, but only on request
    await line.sync(issues, viewer="someone-else", change_operator=True)
    assert (await line.states())["1"] == "external"


@pytest.mark.anyio
async def test_an_implausibly_large_closure_is_held_back_unless_forced(line):
    full = [line.iss(n, ["P1", "sp-1"]) for n in range(1, 13)]
    await line.sync(full)
    # NEGATIVE: a login that sees 3 of 12 would "close" 9; that is a partial view, so nothing closes
    r = await line.sync(full[:3], complete=True)
    assert r["closed_upstream"] == 0 and "looks like a partial view" in r["closure_skipped"]
    assert sum(v == "closed" for v in (await line.states()).values()) == 0
    # POSITIVE: a small closure (1 of 12) is applied normally
    r = await line.sync(full[:11], complete=True)
    assert r["closed_upstream"] == 1 and r["closure_skipped"] is None
    # POSITIVE: the same large closure goes through when the caller confirms it
    r = await line.sync(full[:3], complete=True, force_close=True)
    assert r["closed_upstream"] == 8


@pytest.mark.anyio
async def test_confirm_close_on_a_partial_sync_warns_instead_of_silently_nooping(line):
    await line.sync([line.iss(1, ["P1", "sp-1"]), line.iss(2, ["P1", "sp-1"])])
    # NEGATIVE (#86): --confirm-close used to be silently ignored on a partial sync
    r = await line.sync([line.iss(1, ["P1", "sp-1"])], complete=False, force_close=True)
    assert r["closed_upstream"] == 0 and "no effect on a partial sync" in r["closure_skipped"]
    assert (await line.states())["2"] == "ready"
    # a closed issue carried IN the payload reconciles on any sync, partial or not
    r = await line.sync([line.iss(1, ["P1", "sp-1"]), line.iss(2, ["P1", "sp-1"], state="closed")], complete=False)
    assert r["updated"] == 2 and (await line.states())["2"] == "closed"


@pytest.mark.anyio
async def test_release_with_a_verified_upstream_verdict_closes_the_row(line):
    c, a = line.client, line.ag["a"]
    await line.sync([line.iss(1, ["P1", "sp-1"]), line.iss(2, ["P1", "sp-1"])])
    got = (await c.post("/api/queue/next", json={"agent_id": a, "queue": line.repo})).json()
    ref = got["source_ref"]
    # POSITIVE (#86): releasing with a verified "closed upstream" verdict marks the mirror closed, so the
    # item cannot drift back into `ready` for the next caller
    r = (await c.post("/api/queue/release", json={"agent_id": a, "issue_ref": ref, "gh_state": "closed"})).json()
    assert r["released"] and r["closed_upstream"] == 1
    n = ref.split("#")[1]
    assert (await line.states())[n] == "closed"
    # NEGATIVE: a plain release never touches the mirror's gh_state — the item goes back to ready
    other = "1" if n == "2" else "2"
    assert (await line.states())[other] == "ready"
    r = (await c.post("/api/queue/release", json={"agent_id": a, "issue_ref": f"{line.repo}#{other}"})).json()
    assert r["closed_upstream"] == 0 and (await line.states())[other] == "ready"
    # NEGATIVE: the verdict field accepts nothing but "closed" — it can never re-open a row
    r = await c.post("/api/queue/release", json={"agent_id": a, "issue_ref": f"{line.repo}#{other}",
                                                 "gh_state": "open"})
    assert r.status_code == 422
    # POSITIVE: the verdict is honoured even for a row the seat does not hold (stale row seen in `queue list`)
    r = (await c.post("/api/queue/release", json={"agent_id": line.ag["b"], "issue_ref": f"{line.repo}#{other}",
                                                  "gh_state": "closed"})).json()
    assert r["released"] is False and r["closed_upstream"] == 1
    assert (await line.states())[other] == "closed"


def _r(n, band, pts, cluster=None, repo="zz/x"):
    return {"source_ref": f"{repo}#{n}", "repo": repo, "band": band, "points": pts, "cluster": cluster, "gh_created_at": None}


def test_clusters_take_the_best_member_priority_and_split_at_the_point_cap():
    from app.workq import form_clusters

    units = form_clusters([_r(1, 3, 2, "ingest"), _r(2, 1, 5, "ingest"), _r(3, 2, 1),          # P3+P1 cluster, a P2 single
                           _r(4, 3, 8, "big"), _r(5, 3, 8, "big"),                              # 16 points: split at 13
                           _r(6, 2, 2, "ingest", repo="zz/other")])                              # same name, other repo
    refs = [[m["source_ref"].split("#")[1] for m in u] for u in units]
    assert refs[0] == ["2", "1"]                       # P1 cluster first, led by its highest member; the P3 rides along
    assert ["3"] in refs and ["6"] in refs             # a single stays single; a cluster never spans repositories
    assert sorted(m for u in refs if u[0] in "45" for m in u) == ["4", "5"] and ["4", "5"] not in refs  # over the cap: split


@pytest.mark.anyio
async def test_work_next_claims_a_whole_cluster_or_nothing(line):
    c, a, b = line.client, line.ag["a"], line.ag["b"]
    await line.sync([line.iss(1, ["P3", "sp-2", "cluster:retry"]), line.iss(2, ["P1", "sp-3", "cluster:retry"]),
                     line.iss(3, ["P2", "sp-1"])])
    r = (await c.post("/api/queue/next", json={"agent_id": a, "queue": line.repo})).json()
    assert [m["source_ref"].split("#")[1] for m in r["members"]] == ["2", "1"]      # POSITIVE: both members, P1 leads
    assert r["cluster_priority"] == 1 and r["cluster_points"] == 5
    st = await line.states()
    assert st["1"] == st["2"] == "claimed" and st["3"] == "ready"
    # the holder resumes the same unit; NEGATIVE: the other seat gets the single, never a half cluster
    assert (await c.post("/api/queue/next", json={"agent_id": a, "queue": line.repo})).json()["resumed"] is True
    other = (await c.post("/api/queue/next", json={"agent_id": b, "queue": line.repo})).json()
    assert [m["source_ref"].split("#")[1] for m in other["members"]] == ["3"]


@pytest.mark.anyio
async def test_use_case_is_ignored_for_triaged_items_on_the_active_board(line):
    """#98: `use-case` stays a global exclusion EXCEPT items on the active sprint board that are fully
    triaged (P*/band + sp-* + cluster:*) and carry none of needs-spec/pending-deploy/deployed."""
    c, a, b = line.client, line.ag["a"], line.ag["b"]
    # the override keys on the ACTIVE sprint board — resolve it the way next_item does
    active = (await c.get("/api/sprint/current")).json()["sprint_number"]
    await line.sync([
        line.iss(1, ["P1", "sp-1", "cluster:c", "use-case"]),                        # qualified + enrolled
        line.iss(2, ["P1", "sp-1", "use-case"]),                                     # enrolled, no cluster
        line.iss(3, ["P1", "sp-1", "cluster:x", "use-case", "needs-spec"]),          # disqualified
        # #4's excluded_by is first-match 'use-case', yet pending-deploy must still disqualify it
        line.iss(4, ["P1", "sp-1", "cluster:x", "use-case", "pending-deploy"]),
        line.iss(5, ["P1", "sp-1", "cluster:x", "use-case"]),                        # qualified, NOT enrolled
        line.iss(6, ["P3", "sp-1", "cluster:d", "use-case"]),                        # qualified + enrolled
    ])
    for n in (1, 2, 3, 4, 6):
        r = await c.post(f"/api/sprint/{active}/events",
                         json={"issue_number": n, "repo": line.repo, "event_type": "planned",
                               "agent_id": a, "payload": {"origin": "committed"}})
        assert r.status_code == 200, r.text
    st = await line.states()   # the label itself still drives the reported state — display unchanged
    assert st == {"1": "excluded", "2": "excluded", "3": "excluded",
                  "4": "excluded", "5": "excluded", "6": "excluded"}
    # POSITIVE: a sprint-scoped pull hands out #1 despite `use-case`
    r = await c.post("/api/queue/next", json={"agent_id": a, "queue": line.repo, "sprint": active})
    assert r.status_code == 200 and r.json()["source_ref"] == f"{line.repo}#1", r.text
    # POSITIVE: an UNSCOPED pull also sees through the label — the override keys on the ACTIVE board
    r = await c.post("/api/queue/next", json={"agent_id": b, "queue": line.repo})
    assert r.status_code == 200 and r.json()["source_ref"] == f"{line.repo}#6", r.text
    # NEGATIVE: nothing else qualifies — #2 has no cluster, #3/#4 carry disqualifying labels (and #4's
    # excluded_by is 'use-case' first-match: the labels array, not the stored field, is the guard),
    # #5 is triaged but not enrolled — a third seat gets the empty-queue 404
    third = f"wq_uc_{line.repo[-8:]}"
    await c.post("/api/agents", json={"agent_id": third, "owner": "test", "repo": line.repo.split("/")[1]})
    r = await c.post("/api/queue/next", json={"agent_id": third, "queue": line.repo})
    assert r.status_code == 404
    r = await c.post("/api/queue/next", json={"agent_id": third, "queue": line.repo, "sprint": active})
    assert r.status_code == 404


@pytest.mark.anyio
async def test_sprint_scoped_pull_is_journaled(line):
    c, a, b = line.client, line.ag["a"], line.ag["b"]
    # #1 is P2 off-board: above the HIGH_PRIORITY_BAND union, so it is NOT sprint-pullable
    await line.sync([line.iss(1, ["P2", "sp-8"]), line.iss(2, ["P3", "sp-1"])])
    # enroll only #2 on the sprint board, as committed work (any event materializes the sprint_items row)
    r = await c.post(f"/api/sprint/{line.sprint}/events",
                     json={"issue_number": 2, "repo": line.repo, "event_type": "planned",
                           "agent_id": a, "payload": {"origin": "committed"}})
    assert r.status_code == 200, r.text
    # POSITIVE: the sprint-scoped pull hands out the enrolled item even though #1 outranks it globally
    r = await c.post("/api/queue/next", json={"agent_id": a, "queue": line.repo, "sprint": line.sprint})
    assert r.status_code == 200, r.text
    assert r.json()["source_ref"] == f"{line.repo}#2"
    # the exchange is journaled twice: a `claimed` sprint event on the ledger ...
    ev = (await c.get(f"/api/sprint/{line.sprint}/events", params={"issue_number": 2})).json()
    assert any(e["event_type"] == "claimed" and e["agent_id"] == a for e in ev)
    # ... and a `work.next` domain event carrying the outcome
    ev = (await c.get("/api/events", params={"event_type": "work.next"})).json()
    assert any(e["attributes"].get("result") == "claimed" and e["attributes"].get("agent_id") == a
               and e["attributes"].get("sprint") == line.sprint for e in ev)
    # NEGATIVE: another seat scoped to the same sprint (by number or `current`) gets nothing — #2 is
    # claimed, #1 is not enrolled — and the miss is journaled too
    r = await c.post("/api/queue/next", json={"agent_id": b, "queue": line.repo, "sprint": line.sprint})
    assert r.status_code == 404
    r = await c.post("/api/queue/next", json={"agent_id": b, "queue": line.repo, "sprint": 0})
    assert r.status_code == 404     # the test sprint is the highest-numbered active one, so `0` resolves to it
    ev = (await c.get("/api/events", params={"event_type": "work.next"})).json()
    assert any(e["attributes"].get("result") == "empty" and e["attributes"].get("agent_id") == b for e in ev)
    # an unscoped pull still works and auto-enrolls what it touches on the current sprint as `touched`
    r = await c.post("/api/queue/next", json={"agent_id": b, "queue": line.repo})
    assert r.status_code == 200 and r.json()["source_ref"].endswith("#1")


@pytest.mark.anyio
async def test_sprint_pull_takes_high_priority_items_after_the_board_drains(line):
    """2026-12-18 (Alan): sprint scope drains in layers — board members first, then other live
    sprints, then high-priority items (band <= HIGH_PRIORITY_BAND) anywhere in scope."""
    c, a, b = line.client, line.ag["a"], line.ag["b"]
    await line.sync([line.iss(1, ["P1", "sp-2"]),                     # HP, NOT enrolled -> last layer
                     line.iss(2, ["P3", "sp-1"]),                     # enrolled -> first layer
                     line.iss(3, ["P2", "sp-1"])])                    # off-board P2 -> not pullable
    r = await c.post(f"/api/sprint/{line.sprint}/events",
                     json={"issue_number": 2, "repo": line.repo, "event_type": "planned",
                           "agent_id": a, "payload": {"origin": "committed"}})
    assert r.status_code == 200, r.text
    # POSITIVE: the enrolled P3 goes first — the board layer drains before band order applies
    r = await c.post("/api/queue/next", json={"agent_id": a, "queue": line.repo, "sprint": line.sprint})
    assert r.status_code == 200 and r.json()["source_ref"].endswith("#2") \
        and r.json()["pull_tier"] == 0, r.text
    # POSITIVE: the off-board P1 follows — once the board is empty the high-priority layer feeds
    r = await c.post("/api/queue/next", json={"agent_id": b, "queue": line.repo, "sprint": line.sprint})
    assert r.status_code == 200 and r.json()["source_ref"].endswith("#1") \
        and r.json()["pull_tier"] == 2, r.text
    # NEGATIVE: the off-board P2 is never sprint-pullable — layers are sprint/backlog/HP, not "any"
    third = f"wq_hp_{line.repo[-8:]}"
    await c.post("/api/agents", json={"agent_id": third, "owner": "test", "repo": line.repo.split("/")[1]})
    r = await c.post("/api/queue/next", json={"agent_id": third, "queue": line.repo, "sprint": line.sprint})
    assert r.status_code == 404
    assert (await line.states())["3"] == "ready"
    items = (await c.get(f"/api/sprint/{line.sprint}/items")).json()
    assert {i["issue_number"]: i["origin"] for i in items} == {1: "touched", 2: "committed"}


@pytest.mark.anyio
async def test_sprint_pull_drains_the_backlog_layer_before_high_priority(line):
    """Layer 2 (Alan, 2026-12-18): items enrolled on OTHER live sprints — the backlog or the next
    sprint — feed a sprint-scoped pull after the scoped board drains but before high-priority work."""
    c, a, b = line.client, line.ag["a"], line.ag["b"]
    other, done = line.sprint + 1, line.sprint + 2
    await line.sync([line.iss(1, ["P1", "sp-2"]),                     # off-board HP -> layer 3
                     line.iss(2, ["P3", "sp-1"]),                     # scoped board -> layer 1
                     line.iss(3, ["P3", "sp-1"]),                     # other live sprint -> layer 2
                     line.iss(4, ["P2", "sp-1"]),                     # completed sprint -> not pullable
                     line.iss(5, ["P2", "sp-1"])])                    # off-board P2 -> not pullable
    for num, sp in ((2, line.sprint), (3, other), (4, done)):
        r = await c.post(f"/api/sprint/{sp}/events",
                         json={"issue_number": num, "repo": line.repo, "event_type": "planned",
                               "agent_id": a, "payload": {"origin": "committed"}})
        assert r.status_code == 200, r.text
    from app import db
    with db.get_pool().connection() as conn:
        conn.execute("UPDATE sprints SET status='completed' WHERE sprint_number = %s", (done,))
        conn.commit()
    # layer 1: the board member
    r = await c.post("/api/queue/next", json={"agent_id": a, "queue": line.repo, "sprint": line.sprint})
    assert r.status_code == 200 and r.json()["source_ref"].endswith("#2") \
        and r.json()["pull_tier"] == 0, r.text
    # layer 2: the item queued on the other live sprint
    r = await c.post("/api/queue/next", json={"agent_id": b, "queue": line.repo, "sprint": line.sprint})
    assert r.status_code == 200 and r.json()["source_ref"].endswith("#3") \
        and r.json()["pull_tier"] == 1, r.text
    # layer 3: high-priority work anywhere in scope
    third = f"wq_lyr_{line.repo[-8:]}"
    await c.post("/api/agents", json={"agent_id": third, "owner": "test", "repo": line.repo.split("/")[1]})
    r = await c.post("/api/queue/next", json={"agent_id": third, "queue": line.repo, "sprint": line.sprint})
    assert r.status_code == 200 and r.json()["source_ref"].endswith("#1") \
        and r.json()["pull_tier"] == 2, r.text
    # NEGATIVE: nothing left for a fresh seat — the completed-sprint member (#4) and the
    # off-board P2 (#5) stay out (a re-pull by a holder would just resume its own item)
    fourth = f"wq_lyr4_{line.repo[-8:]}"
    await c.post("/api/agents", json={"agent_id": fourth, "owner": "test", "repo": line.repo.split("/")[1]})
    r = await c.post("/api/queue/next", json={"agent_id": fourth, "queue": line.repo, "sprint": line.sprint})
    assert r.status_code == 404
    # the fixture only owns line.sprint; retire the extra sprint rows this test materialized
    with db.get_pool().connection() as conn:
        conn.execute("DELETE FROM sprints WHERE sprint_number = ANY(%s)", ([other, done],))
        conn.commit()


@pytest.mark.anyio
@pytest.mark.parametrize("labels,order,priority,points", [
    ({1: [], 2: ["P2", "sp-3"], 3: ["P2"]}, ["2", "3", "1"], 2, 3),  # untriaged and no-points rows sort last
    ({1: ["sp-1"], 2: ["P3", "sp-3"]}, ["2", "1"], 3, 4),            # no band
    ({1: [], 2: []}, ["1", "2"], None, 0),                             # nothing triaged at all
])
async def test_resume_survives_directly_claimed_untriaged_issues(line, labels, order, priority, points):
    """A direct claim is not triage-gated, so a seat can hold issues with no band or points (was HTTP 500)."""
    c, a, b = line.client, line.ag["a"], line.ag["b"]
    await line.sync([line.iss(n, ls) for n, ls in labels.items()])
    for n in labels:
        r = await c.post("/api/claims/work-item", json={"agent_id": a, "repo": line.repo,
                                                        "work_item": f"issue:{line.repo}#{n}", "paths": []})
        assert r.status_code == 200, r.text
    r = await c.post("/api/queue/next", json={"agent_id": a, "queue": line.repo})
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["resumed"] is True and [m["source_ref"].split("#")[1] for m in got["members"]] == order
    assert (got["cluster_priority"], got["cluster_points"]) == (priority, points)
    # NEGATIVE: held work is still never handed to another seat
    assert (await c.post("/api/queue/next", json={"agent_id": b, "queue": line.repo})).status_code == 404
