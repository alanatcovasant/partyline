"""REST-layer claim validation + work-item claims (needs local Postgres)."""

import pytest

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
async def _clean_test_claims(started_app):
    from app import db

    with db.get_pool().connection() as conn:
        conn.execute(
            "DELETE FROM claims WHERE resource_path LIKE '/t/%%' "
            "OR lower(resource_path) LIKE 'issue:covasant/aura#%%'"
        )
        conn.commit()
    yield


async def _register(client, agent_id):
    await client.post("/api/agents", json={
        "agent_id": agent_id, "owner": "test", "repo": "aura", "branch": "main",
    })


@pytest.mark.parametrize("bad", ["db.py", "app/db.py", "C:\\Users\\x", "/a/b/", "/a/../b"])
async def test_non_canonical_target_is_rejected_with_422(client, bad):
    await _register(client, "rest_v")
    r = await client.post("/api/claims", json={
        "agent_id": "rest_v", "repo": "aura", "resource_path": bad,
    })
    assert r.status_code == 422
    assert "resource_path" in r.text


async def test_work_item_claim_leases_issue_and_paths_together(client):
    await _register(client, "rest_wi")
    r = await client.post("/api/claims/work-item", json={
        "agent_id": "rest_wi", "repo": "aura", "work_item": "issue:covasant/aura#901",
        "paths": ["/t/wi1/pkg", "/t/wi1/other"], "ttl_seconds": 300,
    })
    body = r.json()
    assert body["acquired"] is True
    assert {c["resource_path"] for c in body["claims"]} == {
        "issue:covasant/aura#901", "/t/wi1/pkg", "/t/wi1/other",
    }
    assert next(
        c for c in body["claims"] if c["resource_path"].startswith("issue:")
    )["resource_type"] == "issue"
    for p in ("issue:covasant/aura#901", "/t/wi1/pkg", "/t/wi1/other"):
        await client.post("/api/claims/release", json={
            "agent_id": "rest_wi", "repo": "aura", "resource_path": p,
        })


async def test_work_item_claim_is_all_or_nothing(client):
    """If any path is held, nothing is leased — not even the issue."""
    await _register(client, "rest_a")
    await _register(client, "rest_b")
    await client.post("/api/claims", json={
        "agent_id": "rest_a", "repo": "aura", "resource_path": "/t/wi2/taken",
        "ttl_seconds": 300,
    })
    r = await client.post("/api/claims/work-item", json={
        "agent_id": "rest_b", "repo": "aura", "work_item": "issue:covasant/aura#902",
        "paths": ["/t/wi2/free", "/t/wi2/taken/sub"], "ttl_seconds": 300,
    })
    body = r.json()
    assert body["acquired"] is False
    assert body["blocker"]["agent_id"] == "rest_a"
    claims = (await client.get("/api/claims")).json()
    paths = {c["resource_path"] for c in claims}
    assert "issue:covasant/aura#902" not in paths  # the issue was NOT leased
    assert "/t/wi2/free" not in paths
    await client.post("/api/claims/release", json={
        "agent_id": "rest_a", "repo": "aura", "resource_path": "/t/wi2/taken",
    })


async def test_release_ignores_repo_and_branch_metadata(client):
    """Claims key on resource_path alone; releasing without branch or with different repo spelling must succeed."""
    await _register(client, "rest_rel_owner")
    await _register(client, "rest_rel_other")
    r = await client.post("/api/claims", json={
        "agent_id": "rest_rel_owner",
        "repo": "covasant/Aura",
        "branch": "feat/6793-volume-to-genie",
        "resource_path": "issue:covasant/aura#903",
        "ttl_seconds": 300,
    })
    assert r.json()["acquired"] is True

    # Another agent still cannot release someone else's claim
    other = await client.post("/api/claims/release", json={
        "agent_id": "rest_rel_other",
        "repo": "covasant/Aura",
        "branch": "feat/6793-volume-to-genie",
        "resource_path": "issue:covasant/aura#903",
    })
    assert other.status_code == 200
    assert other.json()["released"] is False

    # Owner releases with omitted branch and different repo spelling (e.g. 'Aura')
    rel = await client.post("/api/claims/release", json={
        "agent_id": "rest_rel_owner",
        "repo": "Aura",
        "resource_path": "issue:covasant/aura#903",
    })
    assert rel.status_code == 200
    assert rel.json()["released"] is True

    claims = (await client.get("/api/claims")).json()
    assert not any(c["resource_path"] == "issue:covasant/aura#903" for c in claims)


async def test_release_matches_legacy_mixed_case_work_item_claim(client):
    """Legacy mixed-case issue URIs written by older `work next` still release via canonical lowercase path."""
    from app import db

    await _register(client, "rest_rel_case")
    ok, _rows, _blocker = db.claim_targets(
        "rest_rel_case", "covasant/Aura", None,
        [("issue:covasant/Aura#904", "issue")],
        "exclusive", "legacy work next", 300,
    )
    assert ok is True

    rel = await client.post("/api/claims/release", json={
        "agent_id": "rest_rel_case",
        "repo": "aura",
        "resource_path": "issue:covasant/aura#904",
    })
    assert rel.status_code == 200
    assert rel.json()["released"] is True
