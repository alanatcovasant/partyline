"""Personal settings and private contact details (#144)."""
import pytest

from test_deciders import HEADER, d  # noqa: F401
from test_questions import q  # noqa: F401
from test_roles import r  # noqa: F401


@pytest.mark.anyio
async def test_save_read_delete_own_profile(r):
    res = await r.client.put(
        f"/api/profiles/{r.a}",
        json={
            "agent_id": r.a,
            "theme": "dark",
            "email": "Alice@Example.COM",
            "teams": "alice@example.com",
            "mobile": "+1 555-010-0200",
            "timezone": "America/New_York",
            "quiet_hours_start": "22:00",
            "quiet_hours_end": "07:30",
            "preferred_channel": "email",
        },
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["theme"] == "dark"
    assert data["email"] == "alice@example.com"
    assert data["preferred_channel"] == "email"

    # Read back
    got = await r.client.get(f"/api/profiles/{r.a}", params={"agent_id": r.a})
    assert got.status_code == 200, got.text
    assert got.json()["mobile"] == "+1 555-010-0200"

    # Never appears in /api/agents
    roster = (await r.client.get("/api/agents", params={"include_stale": "true"})).json()
    row = next(x for x in roster if x["agent_id"] == r.a)
    assert "alice@example.com" not in str(row)
    assert "555-010-0200" not in str(row)

    # Delete
    deleted = await r.client.delete(f"/api/profiles/{r.a}", params={"agent_id": r.a})
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True
    after = (await r.client.get(f"/api/profiles/{r.a}", params={"agent_id": r.a})).json()
    assert after["email"] is None and after["theme"] == "system"


@pytest.mark.anyio
async def test_other_seat_refused_and_admin_allowed(r):
    await r.client.put(f"/api/profiles/{r.a}", json={"agent_id": r.a, "theme": "light", "email": "secret@example.com"})

    # Another regular seat cannot read, edit, or delete
    assert (await r.client.get(f"/api/profiles/{r.a}", params={"agent_id": r.b})).status_code == 403
    assert (await r.client.put(f"/api/profiles/{r.a}", json={"agent_id": r.b, "theme": "dark"})).status_code == 403
    assert (await r.client.delete(f"/api/profiles/{r.a}", params={"agent_id": r.b})).status_code == 403

    # Admin without proof is refused
    assert (await r.client.get(f"/api/profiles/{r.a}", params={"agent_id": r.chief})).status_code == 403

    # Admin with proof can read and update
    admin_h = {HEADER: r.chief_key}
    got = await r.client.get(f"/api/profiles/{r.a}", params={"agent_id": r.chief}, headers=admin_h)
    assert got.status_code == 200 and got.json()["email"] == "secret@example.com"


@pytest.mark.anyio
async def test_role_holder_needs_proof_for_own_profile(r):
    assert (await r.client.put(f"/api/profiles/{r.chief}", json={"agent_id": r.chief, "theme": "dark"})).status_code == 403
    res = await r.client.put(
        f"/api/profiles/{r.chief}",
        json={"agent_id": r.chief, "theme": "dark"},
        headers={HEADER: r.chief_key},
    )
    assert res.status_code == 200 and res.json()["theme"] == "dark"


@pytest.mark.anyio
async def test_invalid_fields_refused(r):
    for payload in [
        {"agent_id": r.a, "email": "not-an-email"},
        {"agent_id": r.a, "mobile": "abc"},
        {"agent_id": r.a, "timezone": "Mars/Olympus_Mons"},
        {"agent_id": r.a, "quiet_hours_start": "25:99"},
        {"agent_id": r.a, "theme": "neon"},
    ]:
        res = await r.client.put(f"/api/profiles/{r.a}", json=payload)
        assert res.status_code == 422, f"{payload}: {res.status_code} {res.text}"
