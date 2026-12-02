"""Unit + Postgres-backed REST tests for Event Subscriptions & Dependency Notifications (#20)."""

from __future__ import annotations

import pytest

from app import events


# --------------------------------------------------------------------------- #
# Pure unit tests (no DB required)
# --------------------------------------------------------------------------- #


def test_targets_overlap_handles_paths_src_refs_and_work_items():
    assert events.targets_overlap("/a/b", "/a/b/c")
    assert events.targets_overlap("/a/b/c", "/a/b")
    assert not events.targets_overlap("/a/foo", "/a/foobar")
    assert events.targets_overlap("src:covasant/Aura/ingestion", "src:covasant/aura/ingestion/router.py")
    assert not events.targets_overlap("src:covasant/aura/ingestion", "src:covasant/aura/ingestion_v2")
    assert events.targets_overlap("issue:covasant/Aura#6793", "issue:covasant/aura#6793")
    assert not events.targets_overlap("issue:covasant/aura#67", "issue:covasant/aura#6793")


def test_matches_filter_scalars_arrays_shas_and_subtrees():
    # Deploy event with issues array + full SHA
    ev_attrs = {
        "build_stamp": "build.20261201.1401",
        "commit_sha": "defabcf1234567890abcdef",
        "issues": [6793, 6801],
        "prs": [6806],
    }
    assert events.matches_filter(
        "deploy.completed", "covasant/Aura", "dev-eastus2", ev_attrs,
        {"target": "DEV-EASTUS2", "repo": "covasant/aura", "issue": 6793},
    )
    assert events.matches_filter(
        "deploy.completed", "covasant/Aura", "dev-eastus2", ev_attrs,
        {"sha": "defabcf", "pr": 6806},
    )
    assert not events.matches_filter(
        "deploy.completed", "covasant/Aura", "dev-eastus2", ev_attrs,
        {"target": "dev-eastus2", "issue": 9999},
    )
    assert not events.matches_filter(
        "deploy.completed", "covasant/Aura", "prod", ev_attrs,
        {"target": "dev-eastus2"},
    )

    # Claim release subtree matching
    assert events.matches_filter(
        "claim.released", "covasant/Aura", "src:covasant/aura/ingestion",
        {"resource_path": "src:covasant/aura/ingestion"},
        {"target": "src:covasant/aura/ingestion/router.py"},
    )


# --------------------------------------------------------------------------- #
# Postgres-backed REST integration tests
# --------------------------------------------------------------------------- #


@pytest.fixture
async def _clean_events(started_app):
    from app import db

    with db.get_pool().connection() as conn:
        conn.execute("DELETE FROM event_subscriptions WHERE agent_id LIKE 'ev_%%'")
        conn.execute(
            "DELETE FROM domain_events WHERE source LIKE 'test_%%' OR target LIKE '/t/ev%%' "
            "OR lower(target) LIKE 'issue:covasant/evtest#%%' OR attributes->>'issue_number' = '77777'"
        )
        conn.execute("DELETE FROM sprint_events WHERE issue_number = 77777")
        conn.execute("DELETE FROM sprint_items WHERE issue_number = 77777")
        conn.execute("DELETE FROM messages WHERE recipient LIKE 'ev_%%'")
        conn.execute("DELETE FROM claims WHERE resource_path LIKE '/t/ev%%' OR lower(resource_path) LIKE 'issue:covasant/evtest#%%'")
        conn.commit()
    yield
    with db.get_pool().connection() as conn:
        conn.execute("DELETE FROM event_subscriptions WHERE agent_id LIKE 'ev_%%'")
        conn.execute(
            "DELETE FROM domain_events WHERE source LIKE 'test_%%' OR target LIKE '/t/ev%%' "
            "OR lower(target) LIKE 'issue:covasant/evtest#%%' OR attributes->>'issue_number' = '77777'"
        )
        conn.execute("DELETE FROM sprint_events WHERE issue_number = 77777")
        conn.execute("DELETE FROM sprint_items WHERE issue_number = 77777")
        conn.execute("DELETE FROM messages WHERE recipient LIKE 'ev_%%'")
        conn.execute("DELETE FROM claims WHERE resource_path LIKE '/t/ev%%' OR lower(resource_path) LIKE 'issue:covasant/evtest#%%'")
        conn.commit()


async def _register(client, agent_id: str):
    r = await client.post("/api/agents", json={"agent_id": agent_id, "owner": "test", "repo": "aura", "branch": "main"})
    assert r.status_code == 200


@pytest.mark.anyio
async def test_claim_release_notifies_waiting_subscriber(client, _clean_events):
    await _register(client, "ev_holder")
    await _register(client, "ev_waiter")

    # Holder acquires a parent path claim
    c = await client.post("/api/claims", json={
        "agent_id": "ev_holder",
        "repo": "covasant/Aura",
        "resource_path": "/t/ev1/pkg",
        "ttl_seconds": 300,
    })
    assert c.json()["acquired"] is True

    # Waiter subscribes to a child path inside the contested directory
    sub = await client.post("/api/subscriptions", json={
        "agent_id": "ev_waiter",
        "event_type": "claim.released",
        "filter": {"target": "/t/ev1/pkg/router.py"},
        "once": True,
        "note": "Resume editing router.py",
    })
    assert sub.status_code == 200
    sub_body = sub.json()
    assert sub_body["already_satisfied"] is False
    sub_id = sub_body["subscription"]["id"]

    # Holder releases the parent claim -> should automatically emit claim.released and notify waiter
    rel = await client.post("/api/claims/release", json={
        "agent_id": "ev_holder",
        "repo": "Aura",
        "resource_path": "/t/ev1/pkg",
    })
    assert rel.status_code == 200
    assert rel.json()["released"] is True

    # Waiter receives an addressed notification message in unread
    unread_resp = await client.get("/api/agents/ev_waiter/unread?only_for_me=true&include_payload=true")
    assert unread_resp.status_code == 200
    unread = unread_resp.json()
    assert len(unread) == 1
    msg = unread[0]
    assert msg["agent_id"] == "partyline_system"
    assert msg["message_type"] == "notification"
    assert msg["recipient"] == "ev_waiter"
    assert "Resume editing router.py" in (msg["payload"] or "")
    assert msg["metadata"]["event_type"] == "claim.released"
    assert msg["metadata"]["subscription_id"] == sub_id

    # One-shot subscription is now marked fired (not active)
    active = (await client.get("/api/subscriptions?agent_id=ev_waiter&status=active")).json()
    assert active == []
    fired = (await client.get("/api/subscriptions?agent_id=ev_waiter&status=fired")).json()
    assert len(fired) == 1 and fired[0]["fire_count"] == 1


@pytest.mark.anyio
async def test_claim_subscribe_short_circuits_when_already_free(client, _clean_events):
    await _register(client, "ev_free_waiter")
    res = await client.post("/api/subscriptions", json={
        "agent_id": "ev_free_waiter",
        "event_type": "claim.released",
        "filter": {"target": "/t/ev_nobody_holds_this"},
        "check_satisfied": True,
    })
    assert res.status_code == 200
    body = res.json()
    assert body["already_satisfied"] is True
    assert body["subscription"] is None


@pytest.mark.anyio
async def test_deploy_completed_wakes_subscriber_and_deduplicates(client, _clean_events):
    await _register(client, "ev_validator")

    sub = await client.post("/api/subscriptions", json={
        "agent_id": "ev_validator",
        "event_type": "deploy.completed",
        "filter": {"target": "dev-eastus2", "issue": 6793},
        "once": True,
        "note": "Run scripts/validate/6793.py",
    })
    assert sub.status_code == 200
    assert sub.json()["already_satisfied"] is False

    # First emit wakes the validator
    ev1 = await client.post("/api/events", json={
        "event_type": "deploy.completed",
        "source": "test_deploy.sh",
        "repo": "covasant/Aura",
        "target": "dev-eastus2",
        "idempotency_key": "test_deploy:dev-eastus2:build.20261201.9999",
        "attributes": {
            "build_stamp": "build.20261201.9999",
            "commit_sha": "abc1234567890",
            "issues": [6793, 6801],
        },
    })
    assert ev1.status_code == 200
    e1 = ev1.json()
    assert e1["duplicate"] is False
    assert e1["matched_count"] == 1
    assert e1["notified_agents"] == ["ev_validator"]

    # Retry with same idempotency_key is a clean duplicate no-op
    ev2 = await client.post("/api/events", json={
        "event_type": "deploy.completed",
        "source": "test_deploy.sh",
        "repo": "covasant/Aura",
        "target": "dev-eastus2",
        "idempotency_key": "test_deploy:dev-eastus2:build.20261201.9999",
        "attributes": {"build_stamp": "build.20261201.9999", "issues": [6793]},
    })
    assert ev2.status_code == 200
    assert ev2.json()["duplicate"] is True

    # A second agent subscribing AFTER the deploy already happened gets already_satisfied=True
    await _register(client, "ev_late_validator")
    late = await client.post("/api/subscriptions", json={
        "agent_id": "ev_late_validator",
        "event_type": "deploy.completed",
        "filter": {"target": "dev-eastus2", "issue": 6793},
        "check_satisfied": True,
    })
    assert late.status_code == 200
    assert late.json()["already_satisfied"] is True
    assert late.json()["detail"]["event"]["id"] == e1["event"]["id"]


@pytest.mark.anyio
async def test_sprint_deployed_event_triggers_deploy_completed_subscribers(client, _clean_events):
    await _register(client, "ev_sprint_watcher")
    await _register(client, "ev_deployer")

    sub = await client.post("/api/subscriptions", json={
        "agent_id": "ev_sprint_watcher",
        "event_type": "deploy.completed",
        "filter": {"target": "dev-eastus2", "issue": 77777},
        "once": True,
    })
    assert sub.json()["already_satisfied"] is False

    rec = await client.post("/api/sprint/18/events", json={
        "issue_number": 77777,
        "repo": "covasant/Aura",
        "event_type": "deployed",
        "agent_id": "ev_deployer",
        "deploy_target": "dev-eastus2",
        "build_stamp": "build.20261201.test",
    })
    assert rec.status_code == 200

    unread_resp = await client.get("/api/agents/ev_sprint_watcher/unread?only_for_me=true&include_payload=true")
    assert unread_resp.status_code == 200
    unread = unread_resp.json()
    assert len(unread) == 1
    assert unread[0]["metadata"]["event_type"] == "deploy.completed"


@pytest.mark.anyio
async def test_cancel_subscription_enforces_ownership_unless_forced(client, _clean_events):
    await _register(client, "ev_owner")
    await _register(client, "ev_other")

    sub = await client.post("/api/subscriptions", json={
        "agent_id": "ev_owner",
        "event_type": "github.issue.closed",
        "filter": {"repo": "covasant/Aura", "issue": 1234},
    })
    sub_id = sub.json()["subscription"]["id"]

    denied = await client.delete(f"/api/subscriptions/{sub_id}?agent_id=ev_other")
    assert denied.status_code == 403

    ok = await client.delete(f"/api/subscriptions/{sub_id}?agent_id=ev_owner")
    assert ok.status_code == 200
    assert ok.json()["cancelled"] is True


@pytest.mark.anyio
async def test_sweep_expired_claims_notifies_claim_released_waiters_once(client, _clean_events):
    from app import db

    await _register(client, "ev_exp_holder")
    await _register(client, "ev_exp_waiter")

    # Holder claims a path, then waiter subscribes to claim.released
    c = await client.post("/api/claims", json={
        "agent_id": "ev_exp_holder",
        "repo": "covasant/Aura",
        "resource_path": "/t/ev_exp/pkg",
        "ttl_seconds": 300,
    })
    assert c.json()["acquired"] is True

    sub = await client.post("/api/subscriptions", json={
        "agent_id": "ev_exp_waiter",
        "event_type": "claim.released",
        "filter": {"target": "/t/ev_exp/pkg"},
        "once": True,
        "note": "Take over after expiry",
    })
    assert sub.json()["already_satisfied"] is False

    # Backdate expires_at so the claim is expired
    with db.get_pool().connection() as conn:
        conn.execute(
            "UPDATE claims SET expires_at = now() - interval '5 seconds' WHERE resource_path = '/t/ev_exp/pkg'"
        )
        conn.commit()

    emitted_1 = events.sweep_expired_claims()
    assert emitted_1 >= 1

    # Second sweep is a clean no-op (expiry_notified_at already stamped)
    emitted_2 = events.sweep_expired_claims(force_scan=True)
    assert emitted_2 == 0

    unread_resp = await client.get("/api/agents/ev_exp_waiter/unread?only_for_me=true&include_payload=true")
    assert unread_resp.status_code == 200
    unread = unread_resp.json()
    assert len(unread) == 1
    assert unread[0]["metadata"]["event_type"] == "claim.expired"
    assert "Take over after expiry" in (unread[0]["payload"] or "")

    # Re-acquiring the expired claim resets expiry_notified_at back to NULL
    re = await client.post("/api/claims", json={
        "agent_id": "ev_exp_waiter",
        "repo": "covasant/Aura",
        "resource_path": "/t/ev_exp/pkg",
        "ttl_seconds": 300,
    })
    assert re.json()["acquired"] is True
    with db.get_pool().connection() as conn:
        row = conn.execute(
            "SELECT expiry_notified_at FROM claims WHERE resource_path = '/t/ev_exp/pkg'"
        ).fetchone()
    assert row["expiry_notified_at"] is None
