"""A locked seat row must not freeze the server (_seat_touch runs off the event loop).

Needs local Postgres (`docker compose up -d`) like the other REST suites.
"""

from __future__ import annotations

import asyncio
import time
from uuid import uuid4

import pytest

from app import db

pytestmark = pytest.mark.anyio


async def _timed(awaitable):
    started = time.perf_counter()
    resp = await awaitable
    return resp, time.perf_counter() - started


@pytest.mark.parametrize("write", ["claim", "work_item", "progress", "message", "sprint_event"])
async def test_locked_seat_does_not_block_other_requests(client, write):
    tag = uuid4().hex[:10]
    agent, repo = f"zz_seat_{tag}", f"zz/seat-{tag}"
    resp = await client.post("/api/agents", json={"agent_id": agent, "owner": "zz", "repo": repo})
    assert resp.status_code == 200, resp.text
    await asyncio.to_thread(db.upsert_seat, agent, agent, repo=repo)

    # Bodies avoid issue claims and work-status changes: those update the seat inside the
    # primary transaction, so they wait for the row by design (in a worker thread).
    path, body = {
        "claim": ("/api/claims", {"agent_id": agent, "repo": repo, "resource_path": f"/zz/{tag}"}),
        "work_item": ("/api/claims/work-item", {"agent_id": agent, "repo": repo, "work_item": f"/zz/item-{tag}"}),
        "progress": ("/api/progress", {"operation_id": str(uuid4()), "folder": f"zz-{tag}", "agent_id": agent,
                                       "status": "started", "summary": "t", "keep_status": True}),
        "message": ("/api/messages", {"agent_id": agent, "message_type": "status", "payload": "t"}),
        "sprint_event": ("/api/sprint/9999/events", {"agent_id": agent, "repo": repo, "issue_number": 1,
                                                       "event_type": "claimed"}),
    }[write]

    with db.get_pool().connection() as holder:
        holder.execute("SELECT 1 FROM seats WHERE seat_id = %s FOR UPDATE", (agent,))
        write_task = asyncio.create_task(_timed(client.post(path, json=body)))
        slowest = 0.0
        while not write_task.done():
            health, took = await _timed(client.get("/api/health"))
            assert health.status_code == 200
            slowest = max(slowest, took)
            tick = time.perf_counter()
            await asyncio.sleep(0.05)
            slowest = max(slowest, time.perf_counter() - tick)
        resp, write_took = await write_task
        holder.rollback()

    assert resp.status_code == 200, resp.text
    assert slowest < 1.0, f"event loop stalled for {slowest:.1f}s"
    assert write_took < 8.0, f"primary write waited {write_took:.1f}s on a best-effort update"


@pytest.mark.parametrize("table", ["agents", "seats"])
async def test_locked_agent_rows_do_not_delay_other_agents_claims(client, table):
    tag = uuid4().hex[:10]
    stuck, other, repo = f"zz_stuck_{tag}", f"zz_other_{tag}", f"zz/fleet-{tag}"
    for agent in (stuck, other):
        resp = await client.post("/api/agents", json={"agent_id": agent, "owner": "zz", "repo": repo})
        assert resp.status_code == 200, resp.text
        await asyncio.to_thread(db.upsert_seat, agent, agent, repo=repo)

    with db.get_pool().connection() as holder:
        # NO KEY UPDATE is the lock an ordinary heartbeat or seat UPDATE takes.
        holder.execute(f"SELECT 1 FROM {table} WHERE agent_id = %s FOR NO KEY UPDATE", (stuck,))
        stuck_task = asyncio.create_task(_timed(client.post(
            "/api/claims/work-item", json={"agent_id": stuck, "repo": repo, "work_item": f"issue:{repo}#1"})))
        await asyncio.sleep(0.5)
        resp, took = await _timed(client.post(
            "/api/claims", json={"agent_id": other, "repo": repo, "resource_path": f"/zz/{tag}"}))
        # The stuck agent already holds its claim, so a conflicting one is refused.
        refused, _ = await _timed(client.post(
            "/api/claims/work-item", json={"agent_id": other, "repo": repo, "work_item": f"issue:{repo}#1"}))
        stuck_resp, stuck_took = await stuck_task
        holder.rollback()

    assert resp.json()["acquired"] is True
    assert took < 1.0, f"unrelated claim waited {took:.1f}s for another agent's row"
    assert refused.json()["acquired"] is False
    assert stuck_resp.json()["acquired"] is True
    assert stuck_took < 8.0, f"claim waited {stuck_took:.1f}s on best-effort updates"


async def test_issue_claim_still_marks_the_agent_busy(client):
    tag = uuid4().hex[:10]
    agent, repo = f"zz_busy_{tag}", f"zz/busy-{tag}"
    await client.post("/api/agents", json={"agent_id": agent, "owner": "zz", "repo": repo})
    resp = await client.post(
        "/api/claims/work-item", json={"agent_id": agent, "repo": repo, "work_item": f"issue:{repo}#7"})
    assert resp.json()["acquired"] is True
    rows = (await client.get("/api/agents", params={"work_status": "busy", "repo": repo})).json()
    assert [(r["agent_id"], r["work_status_issue_ref"]) for r in rows] == [(agent, f"{repo}#7")]
