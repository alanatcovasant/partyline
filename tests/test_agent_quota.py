"""Client-pushed AI-subscription quota snapshot (#101).

The agent is the authority — metewright runs client-side where the provider
credentials live; the server stores the latest snapshot per agent plus a
freshness clock, and renders a one-line summary for rosters. Stale evidence
must display as stale, never as current.
"""

import pytest


def _snap(source="metewright", seats=None, **kw):
    s = {"schema": "partyline.quota.v1", "source": source, "observed_at": "2026-12-16T22:00:00Z"}
    if seats is not None:
        s["seats"] = seats
    s.update(kw)
    return s


SEAT = {
    "provider": "claude", "account": "default", "seat": "primary",
    "state": "available", "fresh": True,
    "windows": [
        {"label": "five_hour", "unit": "percent", "remaining": 87.0, "state": "available",
         "reset_at": "2026-12-17T03:00:00Z"},
        {"label": "weekly", "unit": "percent", "remaining": 62.0, "state": "available",
         "reset_at": "2026-12-22T00:00:00Z"},
    ],
}


@pytest.mark.anyio
async def test_quota_snapshot_round_trips_and_summarizes(client):
    await client.post("/api/agents", json={"agent_id": "quota_a", "owner": "alan", "repo": "partyline"})
    resp = await client.patch("/api/agents/quota_a/quota", json={"quota": _snap(seats=[SEAT])})
    assert resp.status_code == 200
    data = resp.json()
    assert data["quota"]["seats"][0]["provider"] == "claude"
    assert data["quota_at"] is not None

    listed = (await client.get("/api/agents")).json()
    row = next(a for a in listed if a["agent_id"] == "quota_a")
    assert row["quota"]["schema"] == "partyline.quota.v1"
    # summary shows the binding window — min remaining across the seat's windows
    assert row["quota_summary"] == "claude/primary 62% available"
    assert row["quota_stale"] is False


@pytest.mark.anyio
async def test_manual_subscription_label_renders(client):
    await client.post("/api/agents", json={"agent_id": "quota_manual", "owner": "alan", "repo": "partyline"})
    resp = await client.patch(
        "/api/agents/quota_manual/quota",
        json={"quota": _snap(source="manual", subscription="Devin Pro", seats=[])},
    )
    assert resp.status_code == 200
    row = next(a for a in (await client.get("/api/agents")).json() if a["agent_id"] == "quota_manual")
    assert row["quota_summary"] == "Devin Pro"
    assert row["quota_stale"] is False


@pytest.mark.anyio
async def test_stale_evidence_is_flagged_not_trusted(client):
    await client.post("/api/agents", json={"agent_id": "quota_stale", "owner": "alan", "repo": "partyline"})
    stale_seat = {**SEAT, "fresh": False, "state": "unknown", "windows": []}
    await client.patch("/api/agents/quota_stale/quota", json={"quota": _snap(seats=[stale_seat])})
    row = next(a for a in (await client.get("/api/agents")).json() if a["agent_id"] == "quota_stale")
    assert row["quota_stale"] is True
    assert row["quota_summary"].endswith("(stale)")


@pytest.mark.anyio
async def test_summary_shows_only_the_agent_own_provider_seat(client):
    """A devin-pl agent burns its devin seat — the roster shows just it (+N more)."""
    await client.post("/api/agents", json={
        "agent_id": "quota_mine", "owner": "alan", "repo": "partyline", "harness": "devin"})
    seats = [
        {**SEAT, "provider": "claude"},
        {**SEAT, "provider": "devin",
         "windows": [{"label": "PT5H", "unit": "percent", "remaining": 42.0,
                      "state": "constrained", "reset_at": None}]},
        {**SEAT, "provider": "antigravity"},
        {**SEAT, "provider": "kimi"},
    ]
    await client.patch("/api/agents/quota_mine/quota", json={"quota": _snap(seats=seats)})
    row = next(a for a in (await client.get("/api/agents")).json() if a["agent_id"] == "quota_mine")
    assert row["quota_summary"] == "devin/primary 42% available; +3 more"


@pytest.mark.anyio
async def test_launcher_alias_maps_to_provider(client):
    """`agy-pl` agents show the antigravity seat, not their literal harness name."""
    await client.post("/api/agents", json={
        "agent_id": "quota_agy", "owner": "alan", "repo": "partyline", "harness": "agy"})
    seats = [{**SEAT, "provider": "claude"}, {**SEAT, "provider": "antigravity"}]
    await client.patch("/api/agents/quota_agy/quota", json={"quota": _snap(seats=seats)})
    row = next(a for a in (await client.get("/api/agents")).json() if a["agent_id"] == "quota_agy")
    assert row["quota_summary"].startswith("antigravity/")
    assert "claude" not in row["quota_summary"]


@pytest.mark.anyio
async def test_unmatched_harness_falls_back_to_first_three(client):
    """Harness-less or unmapped agents still get a top-3 readout, never an empty one."""
    await client.post("/api/agents", json={
        "agent_id": "quota_nomap", "owner": "alan", "repo": "partyline"})
    seats = [{**SEAT, "provider": p} for p in ("claude", "kimi", "codex", "grok")]
    await client.patch("/api/agents/quota_nomap/quota", json={"quota": _snap(seats=seats)})
    row = next(a for a in (await client.get("/api/agents")).json() if a["agent_id"] == "quota_nomap")
    assert row["quota_summary"].count(";") == 2  # exactly three seats, no "+more"


@pytest.mark.anyio
async def test_no_quota_renders_null_not_fabricated(client):
    await client.post("/api/agents", json={"agent_id": "quota_none", "owner": "alan", "repo": "partyline"})
    row = next(a for a in (await client.get("/api/agents")).json() if a["agent_id"] == "quota_none")
    assert row["quota"] is None and row["quota_summary"] is None


@pytest.mark.anyio
async def test_quota_can_be_cleared(client):
    await client.post("/api/agents", json={"agent_id": "quota_clear", "owner": "alan", "repo": "partyline"})
    await client.patch("/api/agents/quota_clear/quota", json={"quota": _snap(seats=[SEAT])})
    resp = await client.patch("/api/agents/quota_clear/quota", json={"quota": None})
    assert resp.status_code == 200
    data = resp.json()
    assert data["quota"] is None and data["quota_at"] is None


@pytest.mark.anyio
async def test_quota_404_when_unregistered(client):
    resp = await client.patch("/api/agents/no_such_agent/quota", json={"quota": _snap()})
    assert resp.status_code == 404


@pytest.mark.anyio
async def test_quota_422_when_body_empty(client):
    await client.post("/api/agents", json={"agent_id": "quota_empty", "owner": "alan", "repo": "partyline"})
    resp = await client.patch("/api/agents/quota_empty/quota", json={})
    assert resp.status_code == 422


@pytest.mark.anyio
async def test_reregister_preserves_quota_snapshot(client):
    """A re-register carries no quota field — an existing snapshot must survive it."""
    await client.post("/api/agents", json={"agent_id": "quota_keep", "owner": "alan", "repo": "partyline"})
    await client.patch("/api/agents/quota_keep/quota", json={"quota": _snap(seats=[SEAT])})
    resp = await client.post("/api/agents",
                             json={"agent_id": "quota_keep", "owner": "alan", "repo": "partyline",
                                   "branch": "develop"})
    assert resp.status_code == 200
    assert resp.json()["quota"]["seats"][0]["provider"] == "claude"
