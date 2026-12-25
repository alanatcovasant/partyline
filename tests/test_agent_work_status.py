"""Agent operational work-status API and lifecycle coupling (#121).

Needs local Postgres (`docker compose up -d`) like the other REST suites. The tests use
unique zz/ ids so leftover rows from other suites cannot satisfy or break a filter.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from app import db

pytestmark = pytest.mark.anyio


def _suffix() -> str:
    return uuid4().hex[:10]


async def _register(client, agent_id: str, owner: str = "ws-test", repo: str = "zz/ws-test"):
    resp = await client.post("/api/agents", json={"agent_id": agent_id, "owner": owner, "repo": repo})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _row(rows, agent_id):
    return next((r for r in rows if r["agent_id"] == agent_id), None)


def _age_agent(agent_id: str, seconds: int) -> None:
    with db.get_pool().connection() as conn:
        conn.execute(
            "UPDATE agents SET last_heartbeat = now() - make_interval(secs => %s) WHERE agent_id = %s",
            (seconds, agent_id),
        )
        conn.commit()


async def test_status_patch_round_trip_all_states_and_seat_sync(client):
    agent = f"ws_round_{_suffix()}"
    await _register(client, agent)

    expected_seat = {"available": "idle", "busy": "working", "blocked": "blocked", "away": "idle"}
    for state in ("available", "busy", "blocked", "away"):
        resp = await client.patch(
            f"/api/agents/{agent}/status",
            json={
                "work_status": state,
                "note": f"state is {state}",
                "issue_ref": "issue:alanatcovasant/partyline#121",
            },
        )
        assert resp.status_code == 200, resp.text
        row = resp.json()
        assert row["work_status"] == state
        assert row["work_status_note"] == f"state is {state}"
        assert row["work_status_issue_ref"] == "alanatcovasant/partyline#121"
        assert row["work_status_updated_at"] is not None
        assert row["status"] == "live"  # heartbeat presence wire field is unchanged in shape

        seat = (await client.get(f"/api/seats/{agent}")).json()
        assert seat["status"] == expected_seat[state]

    journal = (await client.get(f"/api/seats/{agent}/journal")).json()
    assert journal
    assert any(j["action"] in {"started", "work_status"} for j in journal)


async def test_status_patch_clears_stale_note_and_issue_when_omitted(client):
    agent = f"ws_clear_{_suffix()}"
    await _register(client, agent)
    await client.patch(
        f"/api/agents/{agent}/status",
        json={"work_status": "blocked", "note": "waiting on review", "issue_ref": "o/r#1"},
    )
    resp = await client.patch(f"/api/agents/{agent}/status", json={"work_status": "available"})
    assert resp.status_code == 200
    row = resp.json()
    assert row["work_status"] == "available"
    assert row["work_status_note"] is None
    assert row["work_status_issue_ref"] is None


async def test_status_patch_rejects_invalid_enum_and_unknown_agent(client):
    agent = f"ws_neg_{_suffix()}"
    await _register(client, agent)

    resp = await client.patch(f"/api/agents/{agent}/status", json={"work_status": "free"})
    assert resp.status_code == 422

    resp = await client.patch(
        f"/api/agents/ws_missing_{_suffix()}/status",
        json={"work_status": "available"},
    )
    assert resp.status_code == 404


async def test_agents_filters_status_repo_owner_and_reading(client):
    suffix = _suffix()
    owner = f"wsowner{suffix}"
    repo = f"zz/ws-{suffix}"
    ids = {state: f"ws_{state}_{suffix}" for state in ("available", "busy", "blocked", "away")}
    for state, agent in ids.items():
        await _register(client, agent, owner=owner, repo=repo)
        resp = await client.patch(f"/api/agents/{agent}/status", json={"work_status": state})
        assert resp.status_code == 200

    resp = await client.get(
        "/api/agents",
        params={"work_status": "available", "repo": repo, "owner": owner},
    )
    assert resp.status_code == 200
    rows = resp.json()
    assert [r["agent_id"] for r in rows] == [ids["available"]]

    resp = await client.get(
        "/api/agents",
        params={"work_status": "busy,blocked", "repo": repo, "owner": owner},
    )
    assert {r["agent_id"] for r in resp.json()} == {ids["busy"], ids["blocked"]}

    unread_available = f"ws_unread_{suffix}"
    await _register(client, unread_available, owner=owner, repo=repo)
    await client.patch(f"/api/agents/{unread_available}/status", json={"work_status": "available"})
    await client.post(
        "/api/checkpoints",
        json={"agent_id": ids["available"], "last_read_message_id": 0},
    )
    resp = await client.get(
        "/api/agents",
        params={
            "work_status": "available",
            "repo": repo,
            "owner": owner,
            "only_reading": "true",
        },
    )
    assert [r["agent_id"] for r in resp.json()] == [ids["available"]]

    resp = await client.get("/api/agents", params={"work_status": "not-a-state"})
    assert resp.status_code == 422


async def test_stale_available_agent_is_excluded_unless_include_stale(client):
    suffix = _suffix()
    owner = f"wsowner{suffix}"
    repo = f"zz/ws-{suffix}"
    agent = f"ws_stale_{suffix}"
    await _register(client, agent, owner=owner, repo=repo)
    await client.patch(f"/api/agents/{agent}/status", json={"work_status": "available"})
    _age_agent(agent, 2 * 86400)

    params = {"work_status": "available", "repo": repo, "owner": owner}
    assert _row((await client.get("/api/agents", params=params)).json(), agent) is None

    historical = (await client.get("/api/agents", params={**params, "include_stale": "true"})).json()
    assert _row(historical, agent)["work_status"] == "available"
    assert _row(historical, agent)["status"] == "stale"

    live_only = (
        await client.get(
            "/api/agents",
            params={**params, "include_stale": "true", "only_live": "true"},
        )
    ).json()
    assert _row(live_only, agent) is None


async def test_progress_start_block_done_drive_work_status(client):
    suffix = _suffix()
    agent = f"ws_prog_{suffix}"
    folder = f"zz-ws-{suffix}"
    issue = "alanatcovasant/partyline#121"
    await _register(client, agent)

    resp = await client.post(
        "/api/progress",
        json={
            "folder": folder,
            "agent_id": agent,
            "status": "started",
            "summary": "implement work status",
            "issue_ref": issue,
        },
    )
    assert resp.status_code == 200, resp.text
    row = _row((await client.get("/api/agents")).json(), agent)
    assert row["work_status"] == "busy"
    assert row["work_status_note"] == "implement work status"
    assert row["work_status_issue_ref"] == issue
    assert (await client.get(f"/api/seats/{agent}")).json()["status"] == "working"

    resp = await client.post(
        "/api/progress",
        json={
            "folder": folder,
            "agent_id": agent,
            "status": "blocked",
            "summary": "waiting on schema review",
            "issue_ref": issue,
        },
    )
    assert resp.status_code == 200, resp.text
    row = _row((await client.get("/api/agents")).json(), agent)
    assert row["work_status"] == "blocked"
    assert row["work_status_note"] == "waiting on schema review"
    assert (await client.get(f"/api/seats/{agent}")).json()["status"] == "blocked"

    resp = await client.post(
        "/api/progress",
        json={"folder": folder, "agent_id": agent, "status": "done", "summary": "done"},
    )
    assert resp.status_code == 200, resp.text
    row = _row((await client.get("/api/agents")).json(), agent)
    assert row["work_status"] == "available"
    assert row["work_status_note"] is None
    assert row["work_status_issue_ref"] is None
    assert (await client.get(f"/api/seats/{agent}")).json()["status"] == "idle"

    resp = await client.post(
        "/api/progress",
        json={"folder": folder, "agent_id": agent, "status": "started", "summary": "second task"},
    )
    assert resp.status_code == 200, resp.text
    resp = await client.post(
        "/api/progress",
        json={"folder": folder, "agent_id": agent, "status": "cancelled", "summary": "cancelled"},
    )
    assert resp.status_code == 200, resp.text
    row = _row((await client.get("/api/agents")).json(), agent)
    assert row["work_status"] == "available"


async def test_progress_keep_status_suppresses_automatic_transitions(client):
    suffix = _suffix()
    agent = f"ws_keep_{suffix}"
    folder = f"zz-ws-{suffix}"
    await _register(client, agent)
    await client.patch(f"/api/agents/{agent}/status", json={"work_status": "away", "note": "manual away"})

    for status in ("started", "done"):
        resp = await client.post(
            "/api/progress",
            json={
                "folder": folder,
                "agent_id": agent,
                "status": status,
                "summary": f"{status} without capacity change",
                "keep_status": True,
            },
        )
        assert resp.status_code == 200, resp.text
    row = _row((await client.get("/api/agents")).json(), agent)
    assert row["work_status"] == "away"
    assert row["work_status_note"] == "manual away"


async def test_blocked_message_drives_blocked_status(client):
    agent = f"ws_msg_{_suffix()}"
    await _register(client, agent)
    resp = await client.post(
        "/api/messages",
        json={
            "agent_id": agent,
            "message_type": "blocked",
            "summary": "need credentials",
            "payload": "need credentials before deploy validation",
            "issue_ref": "alanatcovasant/partyline#121",
        },
    )
    assert resp.status_code == 200, resp.text
    row = _row((await client.get("/api/agents")).json(), agent)
    assert row["work_status"] == "blocked"
    assert row["work_status_note"] == "need credentials"
    assert row["work_status_issue_ref"] == "alanatcovasant/partyline#121"


async def test_claim_and_work_release_drive_busy_then_available(client):
    suffix = _suffix()
    agent = f"ws_claim_{suffix}"
    repo = f"zz/ws-{suffix}"
    issue_ref = f"{repo}#1"
    work_item = f"issue:{issue_ref}"
    await _register(client, agent, repo=repo)

    resp = await client.post(
        "/api/claims/work-item",
        json={"agent_id": agent, "repo": repo, "work_item": work_item, "paths": []},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["acquired"] is True
    row = _row((await client.get("/api/agents")).json(), agent)
    assert row["work_status"] == "busy"
    assert row["work_status_issue_ref"] == issue_ref

    resp = await client.post(
        "/api/queue/release",
        json={"agent_id": agent, "issue_ref": issue_ref},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["released"] is True
    row = _row((await client.get("/api/agents")).json(), agent)
    assert row["work_status"] == "available"


async def test_work_release_keep_status_leaves_explicit_state_alone(client):
    suffix = _suffix()
    agent = f"ws_relkeep_{suffix}"
    repo = f"zz/ws-{suffix}"
    issue_ref = f"{repo}#1"
    await _register(client, agent, repo=repo)
    resp = await client.post(
        "/api/claims/work-item",
        json={"agent_id": agent, "repo": repo, "work_item": f"issue:{issue_ref}", "paths": []},
    )
    assert resp.json()["acquired"] is True

    resp = await client.post(
        "/api/queue/release",
        json={"agent_id": agent, "issue_ref": issue_ref, "keep_status": True},
    )
    assert resp.status_code == 200, resp.text
    row = _row((await client.get("/api/agents")).json(), agent)
    assert row["work_status"] == "busy"
    assert row["work_status_issue_ref"] == issue_ref


async def test_work_next_claim_drives_busy_status(client):
    suffix = _suffix()
    agent = f"ws_next_{suffix}"
    repo = f"zz/ws-{suffix}"
    await _register(client, agent, repo=repo)

    resp = await client.post(
        "/api/queue/sync",
        json={
            "agent_id": agent,
            "repo": repo,
            "viewer": "alanatcovasant",
            "complete": True,
            "issues": [{
                "number": 1,
                "title": "implement work status",
                "url": "https://github.com/zz/ws/issues/1",
                "state": "open",
                "labels": ["P1", "sp-1"],
                "assignees": [],
            }],
        },
    )
    assert resp.status_code == 200, resp.text

    resp = await client.post("/api/queue/next", json={"agent_id": agent, "branch": "feat/test"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["source_ref"] == f"{repo}#1"
    row = _row((await client.get("/api/agents")).json(), agent)
    assert row["work_status"] == "busy"
    assert row["work_status_issue_ref"] == f"{repo}#1"

    await client.patch(f"/api/agents/{agent}/status", json={"work_status": "away"})
    resp = await client.post("/api/queue/next", json={"agent_id": agent, "branch": "feat/test"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["resumed"] is True
    row = _row((await client.get("/api/agents")).json(), agent)
    assert row["work_status"] == "busy"
    assert row["work_status_issue_ref"] == f"{repo}#1"


async def test_mcp_set_agent_status_and_filtered_list_agents(client):
    from app import mcp_server

    tools = await mcp_server.mcp.list_tools()
    assert "set_agent_status" in {tool.name for tool in tools}

    suffix = _suffix()
    owner = f"wsowner{suffix}"
    repo = f"zz/ws-{suffix}"
    agent = f"ws_mcp_{suffix}"
    await _register(client, agent, owner=owner, repo=repo)

    row = await mcp_server.set_agent_status(
        agent_id=agent,
        work_status="away",
        note="mcp away",
        issue_ref="issue:alanatcovasant/partyline#121",
    )
    assert row["work_status"] == "away"
    assert row["work_status_note"] == "mcp away"
    assert row["work_status_issue_ref"] == "alanatcovasant/partyline#121"
    assert row["status"] == "live"

    rows = await mcp_server.list_agents(work_status="away", repo=repo, owner=owner)
    assert [r["agent_id"] for r in rows] == [agent]

    errors = await mcp_server.list_agents(work_status="free")
    assert errors and "error" in errors[0]
