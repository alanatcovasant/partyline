"""Admin seat controls (#143): list, edit, retire/restore, block/unblock, and release claims."""
import pytest

from test_deciders import HEADER, d  # noqa: F401
from test_questions import q  # noqa: F401
from test_roles import r  # noqa: F401


@pytest.mark.anyio
async def test_non_admin_and_unproved_are_refused(r):
    h_boss = {HEADER: r.key}
    for method, url, body in [
        ("PATCH", f"/api/admin/seats/{r.a}", {"agent_id": r.b, "display_name": "Nope"}),
        ("POST", f"/api/admin/seats/{r.a}/retire", {"agent_id": r.b, "reason": "x"}),
        ("POST", f"/api/admin/seats/{r.a}/restore", {"agent_id": r.b}),
        ("POST", f"/api/admin/seats/{r.a}/block", {"agent_id": r.b, "reason": "spam"}),
        ("POST", f"/api/admin/seats/{r.a}/unblock", {"agent_id": r.b}),
        ("POST", f"/api/admin/seats/{r.a}/release-claim", {"agent_id": r.b, "resource_path": "issue:t/r#1"}),
    ]:
        # Unproved non-admin
        res = await r.client.request(method, url, json=body)
        assert res.status_code == 403, f"{method} {url}: {res.status_code} {res.text}"
        # Decision maker who is NOT an admin
        res = await r.client.request(method, url, json={**body, "agent_id": r.boss}, headers=h_boss)
        assert res.status_code == 403, f"{method} {url}: {res.status_code} {res.text}"
        # Admin without proof
        res = await r.client.request(method, url, json={**body, "agent_id": r.chief})
        assert res.status_code == 403, f"{method} {url}: {res.status_code} {res.text}"


@pytest.mark.anyio
async def test_list_and_edit_seat(r):
    admin_h = {HEADER: r.chief_key}
    res = await r.client.get("/api/admin/seats", params={"repo": r.repo})
    assert res.status_code == 200, res.text
    rows = res.json()
    ids = {row["agent_id"] for row in rows}
    assert {r.a, r.b, r.boss, r.chief}.issubset(ids)
    chief_row = next(row for row in rows if row["agent_id"] == r.chief)
    assert "admin" in chief_row["roles"]

    res = await r.client.patch(
        f"/api/admin/seats/{r.a}",
        json={"agent_id": r.chief, "display_name": "Agent Alpha", "owner": "newowner", "reason": "rename"},
        headers=admin_h,
    )
    assert res.status_code == 200, res.text
    assert res.json()["display_name"] == "Agent Alpha"
    assert res.json()["owner"] == "newowner"

    log = (await r.client.get("/api/roles/log")).json()
    assert any(e["action"] == "seat_edit" and e["seat"] == r.a and e["decided_by"] == r.chief for e in log)


@pytest.mark.anyio
async def test_block_and_unblock_seat(r):
    admin_h = {HEADER: r.chief_key}
    # Reason is required
    res = await r.client.post(f"/api/admin/seats/{r.a}/block", json={"agent_id": r.chief}, headers=admin_h)
    assert res.status_code == 409, res.text

    res = await r.client.post(
        f"/api/admin/seats/{r.a}/block",
        json={"agent_id": r.chief, "reason": "runaway loop"},
        headers=admin_h,
    )
    assert res.status_code == 200, res.text
    assert res.json()["blocked_reason"] == "runaway loop"

    # Blocked seat cannot post
    res = await r.client.post("/api/messages", json={
        "agent_id": r.a, "message_type": "status", "repo": r.repo, "payload": "hello"
    })
    assert res.status_code == 403, res.text
    assert "runaway loop" in res.text

    # Blocked seat cannot claim
    res = await r.client.post("/api/claims", json={
        "agent_id": r.a, "repo": r.repo, "resource_path": f"issue:{r.repo.lower()}#99901"
    })
    assert res.status_code == 403, res.text
    assert "runaway loop" in res.text

    # Blocked seat cannot answer a question
    qid = (await r.ask(agent_id=r.b, recipient=r.a))["id"]
    res = await r.client.post(f"/api/questions/{qid}/answer", json={"agent_id": r.a, "choice": 1})
    assert res.status_code == 403, res.text
    assert "runaway loop" in res.text

    # Unblock restores posting, claiming, and answering
    res = await r.client.post(f"/api/admin/seats/{r.a}/unblock", json={"agent_id": r.chief, "reason": "fixed"}, headers=admin_h)
    assert res.status_code == 200, res.text
    assert res.json()["blocked_at"] is None

    res = await r.client.post("/api/messages", json={
        "agent_id": r.a, "message_type": "status", "repo": r.repo, "payload": "back"
    })
    assert res.status_code == 200, res.text
    res = await r.client.post(f"/api/questions/{qid}/answer", json={"agent_id": r.a, "choice": 1})
    assert res.status_code == 200, res.text

    log = (await r.client.get("/api/roles/log")).json()
    assert any(e["action"] == "seat_block" and e["seat"] == r.a for e in log)
    assert any(e["action"] == "seat_unblock" and e["seat"] == r.a for e in log)


@pytest.mark.anyio
async def test_retire_and_restore_seat(r):
    admin_h = {HEADER: r.chief_key}
    # Give r.a a message, a claim, and an open question
    msg_res = await r.client.post("/api/messages", json={
        "agent_id": r.a, "message_type": "status", "repo": r.repo, "payload": "history stays"
    })
    assert msg_res.status_code == 200
    msg_id = msg_res.json()["id"]

    claim_path = f"issue:{r.repo.lower()}#99902"
    c_res = await r.client.post("/api/claims", json={"agent_id": r.a, "repo": r.repo, "resource_path": claim_path})
    assert c_res.status_code == 200 and c_res.json()["acquired"]

    qid = (await r.ask(agent_id=r.b, recipient=r.a))["id"]

    # Retire r.a
    res = await r.client.post(
        f"/api/admin/seats/{r.a}/retire",
        json={"agent_id": r.chief, "reason": "decommissioned"},
        headers=admin_h,
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert any(c["resource_path"] == claim_path for c in body["released_claims"])
    assert any(q["id"] == qid for q in body["open_questions"])

    # Hidden from /api/agents
    roster = (await r.client.get("/api/agents", params={"include_stale": "true"})).json()
    assert r.a not in {row["agent_id"] for row in roster}

    # Still visible in /api/admin/seats?state=retired
    retired = (await r.client.get("/api/admin/seats", params={"state": "retired", "repo": r.repo})).json()
    assert r.a in {row["agent_id"] for row in retired}

    # Cannot be addressed
    res = await r.client.post("/api/messages", json={
        "agent_id": r.b, "recipient": r.a, "message_type": "status", "repo": r.repo, "payload": "ping"
    })
    assert res.status_code == 403, res.text
    assert "decommissioned" in res.text

    # History is preserved
    from app import db
    with db.get_pool().connection() as conn:
        assert conn.execute("SELECT payload FROM messages WHERE id = %s", (msg_id,)).fetchone()["payload"] == "history stays"

    # Restore brings it back
    res = await r.client.post(f"/api/admin/seats/{r.a}/restore", json={"agent_id": r.chief, "reason": "needed"}, headers=admin_h)
    assert res.status_code == 200, res.text
    roster = (await r.client.get("/api/agents", params={"include_stale": "true"})).json()
    assert r.a in {row["agent_id"] for row in roster}


@pytest.mark.anyio
async def test_release_another_seats_claim(r):
    admin_h = {HEADER: r.chief_key}
    claim_path = f"issue:{r.repo.lower()}#99903"
    c_res = await r.client.post("/api/claims", json={"agent_id": r.a, "repo": r.repo, "resource_path": claim_path})
    assert c_res.status_code == 200 and c_res.json()["acquired"]

    res = await r.client.post(
        f"/api/admin/seats/{r.a}/release-claim",
        json={"agent_id": r.chief, "resource_path": claim_path, "reason": "stale holder"},
        headers=admin_h,
    )
    assert res.status_code == 200, res.text
    assert res.json()["released"] is True

    # Confirm claim is gone
    claims = (await r.client.get("/api/claims")).json()
    assert claim_path not in {c["resource_path"] for c in claims}
    log = (await r.client.get("/api/roles/log")).json()
    assert any(e["action"] == "seat_release_claim" and e["seat"] == r.a for e in log)
