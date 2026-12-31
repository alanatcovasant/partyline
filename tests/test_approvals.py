"""Scoped, expiring approvals (#147)."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from test_deciders import HEADER, d  # noqa: F401
from test_questions import q  # noqa: F401


@pytest.mark.anyio
async def test_approval_lifecycle_and_negative_cases(d):
    from app import db

    # Request an approval
    res = await d.client.post("/api/approvals", json={
        "agent_id": d.a,
        "action": "deploy",
        "target": "dev-eastus2",
        "commit_sha": "abc1234",
        "reason": "ship fix",
        "ttl_seconds": 3600,
    })
    assert res.status_code == 200, res.text
    aid = res.json()["id"]
    assert res.json()["state"] == "open"

    try:
        # Open approval cannot pass check
        chk = await d.client.post("/api/approvals/check", json={
            "action": "deploy", "target": "dev-eastus2", "commit_sha": "abc1234"
        })
        assert chk.status_code == 409 and "open" in chk.text

        # Non-decision-maker cannot approve
        assert (await d.client.post(f"/api/approvals/{aid}/decide", json={"agent_id": d.b, "approve": True})).status_code == 403
        # Decision maker without proof cannot approve
        assert (await d.client.post(f"/api/approvals/{aid}/decide", json={"agent_id": d.boss, "approve": True})).status_code == 403
        # Decision maker CANNOT approve their own request
        own = (await d.client.post("/api/approvals", json={
            "agent_id": d.boss, "action": "deploy", "target": "dev-eastus2", "commit_sha": "self1"
        })).json()["id"]
        assert (await d.client.post(
            f"/api/approvals/{own}/decide",
            json={"agent_id": d.boss, "approve": True},
            headers={HEADER: d.key},
        )).status_code == 403

        # Approve with proof (and shorten TTL)
        app_res = await d.client.post(
            f"/api/approvals/{aid}/decide",
            json={"agent_id": d.boss, "approve": True, "ttl_seconds": 600, "reason": "lgtm"},
            headers={HEADER: d.key},
        )
        assert app_res.status_code == 200 and app_res.json()["state"] == "approved"

        # Wrong commit does not match
        wrong = await d.client.post("/api/approvals/check", json={
            "action": "deploy", "target": "dev-eastus2", "commit_sha": "deadbeef"
        })
        assert wrong.status_code == 404

        # First valid check succeeds and consumes it
        ok = await d.client.post("/api/approvals/check", json={
            "action": "deploy", "target": "dev-eastus2", "commit_sha": "abc1234", "used_by": "ci"
        })
        assert ok.status_code == 200 and ok.json()["ok"] is True
        assert ok.json()["approval"]["state"] == "used"

        # Second check fails (already used)
        again = await d.client.post("/api/approvals/check", json={
            "action": "deploy", "target": "dev-eastus2", "commit_sha": "abc1234"
        })
        assert again.status_code == 409 and "already used" in again.text

        # Denied approval fails check with reason
        den = (await d.client.post("/api/approvals", json={
            "agent_id": d.a, "action": "deploy", "target": "prod", "commit_sha": "bad1"
        })).json()["id"]
        await d.client.post(
            f"/api/approvals/{den}/decide",
            json={"agent_id": d.boss, "approve": False, "reason": "freeze"},
            headers={HEADER: d.key},
        )
        chk_den = await d.client.post("/api/approvals/check", json={
            "action": "deploy", "target": "prod", "commit_sha": "bad1"
        })
        assert chk_den.status_code == 409 and "freeze" in chk_den.text

        # Withdrawn approval fails check
        wd = (await d.client.post("/api/approvals", json={
            "agent_id": d.a, "action": "deploy", "target": "prod", "commit_sha": "wd1"
        })).json()["id"]
        assert (await d.client.post(f"/api/approvals/{wd}/withdraw", json={"agent_id": d.b})).status_code == 403
        assert (await d.client.post(f"/api/approvals/{wd}/withdraw", json={"agent_id": d.a})).status_code == 200
        chk_wd = await d.client.post("/api/approvals/check", json={
            "action": "deploy", "target": "prod", "commit_sha": "wd1"
        })
        assert chk_wd.status_code == 409 and "withdrawn" in chk_wd.text

        # Concurrent check: exactly one wins
        race = (await d.client.post("/api/approvals", json={
            "agent_id": d.a, "action": "deploy", "target": "race", "commit_sha": "r1"
        })).json()["id"]
        await d.client.post(
            f"/api/approvals/{race}/decide",
            json={"agent_id": d.boss, "approve": True},
            headers={HEADER: d.key},
        )
        from app import approvals
        def _try(worker):
            try:
                return approvals.check_and_consume(
                    approvals.ApprovalCheck(action="deploy", target="race", commit_sha="r1", used_by=worker)
                )["ok"]
            except ValueError:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(_try, ["w1", "w2"]))
        assert results.count(True) == 1 and results.count(False) == 1
    finally:
        with db.get_pool().connection() as conn:
            conn.execute("DELETE FROM approvals WHERE requester = ANY(%s)", ([d.a, d.b, d.boss],))
            conn.commit()
