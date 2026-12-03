from uuid import uuid4

import pytest

from app.standup import standup


def test_since_hours_bounds_are_refused():
    for bad in (0, -1, 721):
        with pytest.raises(ValueError):
            standup(since_hours=bad)


@pytest.mark.anyio
async def test_standup_rolls_up_by_owner(client):
    from app import db

    sfx = uuid4().hex[:8]
    a1, a2, b1 = f"su_a1_{sfx}", f"su_a2_{sfx}", f"su_b1_{sfx}"
    sprint_no = 990000 + int(sfx[:5], 16)
    for agent, owner in ((a1, "su_alan"), (a2, "su_alan"), (b1, "su_bob")):
        await client.post("/api/agents", json={"agent_id": agent, "owner": owner, "repo": "zz/su"})
    try:
        with db.get_pool().connection() as conn:
            conn.execute("INSERT INTO sprints (sprint_number, title) VALUES (%s, 'zz standup')", (sprint_no,))
            # shipped sprint item (owner named by agent id) + in-flight sprint item for bob
            conn.execute(
                """INSERT INTO sprint_items (sprint_number, repo, issue_number, title, stage, points, owner)
                   VALUES (%s, 'zz/su', 1, 'shipped thing', '2', 5, %s)""", (sprint_no, a1))
            conn.execute(
                """INSERT INTO sprint_items (sprint_number, repo, issue_number, title, stage, points, owner)
                   VALUES (%s, 'zz/su', 2, 'flying thing', '1b', 3, %s)""", (sprint_no, b1))
            # progress: done + active for alan's fleet, blocked for bob, queued is noise
            for n, (agent, status, title) in enumerate(((a1, "done", "did it"), (a2, "active", "doing it"),
                                                         (b1, "blocked", "stuck"), (a1, "queued", "backlog noise"))):
                conn.execute(
                    """INSERT INTO progress_tasks (id, folder, title, status, agent_id, summary)
                       VALUES (%s, %s, %s, %s, %s, %s)""",
                    (str(uuid4()), f"zz-su-{sfx}-{n}", title, status, agent, title))
            conn.execute(
                """INSERT INTO messages (agent_id, message_type, summary) VALUES (%s, 'blocked', 'waiting on API')""",
                (a2,))
            conn.execute(
                """INSERT INTO claims (agent_id, repo, resource_path, resource_type, expires_at)
                   VALUES (%s, 'zz/su', %s, 'issue', now() + interval '1 hour')""",
                (a1, f"issue:zz/su#{sfx[:4]}"))
            conn.execute(
                """INSERT INTO event_subscriptions (agent_id, event_type, expires_at)
                   VALUES (%s, 'deploy.completed', now() + interval '1 hour')""", (b1,))
            conn.commit()

        r = await client.get("/api/standup", params={"since_hours": 24})
        assert r.status_code == 200, r.text
        data = r.json()
        people = {p["owner"]: p for p in data["people"] if p["owner"].startswith("su_")}
        assert set(people) == {"su_alan", "su_bob"}
        alan, bob = people["su_alan"], people["su_bob"]
        assert sorted(alan["agents"]) == [a1, a2]
        assert [e["title"] for e in alan["completed"] if e["kind"] == "sprint"] == ["shipped thing"]
        assert data["totals"]["shipped_points"] >= 5
        assert {e["kind"] for e in alan["in_flight"]} >= {"progress", "claim"}
        assert "backlog noise" not in [e["title"] for p in people.values() for s in
                                       ("completed", "in_flight", "blocked") for e in p[s]]
        assert [e["title"] for e in alan["blocked"]] == ["waiting on API"]
        assert {e["title"] for e in bob["in_flight"]} == {"flying thing"}
        assert [e["kind"] for e in bob["blocked"]] == ["progress"]
        assert [e["event_type"] for e in bob["waiting_on"]] == ["deploy.completed"]

        # owner filter narrows to one person; unknown owner is an empty rollup, not an error
        only = (await client.get("/api/standup", params={"owner": "su_bob"})).json()
        assert [p["owner"] for p in only["people"]] == ["su_bob"]
        empty = (await client.get("/api/standup", params={"owner": "su_nobody"})).json()
        assert empty["people"] == [] and empty["totals"]["people"] == 0
        # sprint filter keeps only that sprint's items
        other = (await client.get("/api/standup", params={"sprint": sprint_no + 1})).json()
        assert not [e for p in other["people"] for e in p["completed"] if e["kind"] == "sprint"]
        assert (await client.get("/api/standup", params={"since_hours": 0})).status_code == 422
    finally:
        with db.get_pool().connection() as conn:
            conn.execute("DELETE FROM sprint_items WHERE sprint_number=%s", (sprint_no,))
            conn.execute("DELETE FROM sprints WHERE sprint_number=%s", (sprint_no,))
            conn.execute("DELETE FROM progress_tasks WHERE folder LIKE %s", (f"zz-su-{sfx}%",))
            conn.execute("DELETE FROM messages WHERE agent_id = ANY(%s)", ([a1, a2, b1],))
            conn.execute("DELETE FROM claims WHERE agent_id = ANY(%s)", ([a1, a2, b1],))
            conn.execute("DELETE FROM event_subscriptions WHERE agent_id = ANY(%s)", ([a1, a2, b1],))
            conn.execute("DELETE FROM agents WHERE agent_id = ANY(%s)", ([a1, a2, b1],))
            conn.commit()


@pytest.mark.anyio
async def test_standup_date_window_resolves_viewer_email_and_owner_alias(client):
    from app import db

    sfx = uuid4().hex[:8]
    canonical = f"zz_owner_{sfx}"
    legacy = f"zz_legacy_{sfx}"
    other = f"zz_other_{sfx}"
    email = f"zz.{sfx}@example.com"
    agent = f"zz_agent_{sfx}"
    other_agent = f"zz_other_agent_{sfx}"
    sprint_no = 98900000 + int(sfx[:5], 16)
    day = "2099-01-15"
    try:
        r = await client.post("/api/agents", json={
            "agent_id": agent, "owner": canonical, "repo": "zz/su",
            "owner_email": email, "owner_display_name": "ZZ Owner",
            "owner_aliases": [legacy],
        })
        assert r.status_code == 200, r.text
        assert r.json()["owner_email"] == email
        await client.post("/api/agents", json={"agent_id": other_agent, "owner": other, "repo": "zz/su"})

        with db.get_pool().connection() as conn:
            rows = conn.execute("SELECT alias, owner FROM owner_aliases WHERE alias IN (%s, %s)", (legacy.lower(), canonical.lower())).fetchall()
            assert {r["alias"]: r["owner"] for r in rows}[legacy.lower()] == canonical
            conn.execute("INSERT INTO sprints (sprint_number, title) VALUES (%s, 'zz standup date')", (sprint_no,))
            conn.execute(
                """INSERT INTO sprint_items (sprint_number, repo, issue_number, title, stage, points, owner, updated_at)
                   VALUES (%s, 'zz/su', 10, 'alias shipped', '2', 2, %s, '2099-01-15T12:00:00+00:00')""",
                (sprint_no, legacy))
            conn.execute(
                """INSERT INTO sprint_items (sprint_number, repo, issue_number, title, stage, points, owner, updated_at)
                   VALUES (%s, 'zz/su', 11, 'other shipped', '2', 2, %s, '2099-01-15T12:00:00+00:00')""",
                (sprint_no, other))
            conn.execute(
                """INSERT INTO sprint_items (sprint_number, repo, issue_number, title, stage, points, owner, updated_at)
                   VALUES (%s, 'zz/su', 12, 'outside day', '2', 2, %s, '2099-01-16T00:30:00+00:00')""",
                (sprint_no, legacy))
            conn.commit()

        r = await client.get("/api/standup", params={"date": day, "viewer_email": email, "tz_offset_minutes": 0})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["window_mode"] == "date" and data["date"] == day
        assert data["resolved_owner"] == canonical and data["owner_resolution"] == "viewer_email"
        mine = [p for p in data["people"] if p["owner"] == canonical]
        assert len(mine) == 1
        titles = [e["title"] for e in mine[0]["completed"]]
        assert "alias shipped" in titles
        assert "other shipped" not in titles and "outside day" not in titles
        assert not [p for p in data["people"] if p["owner"] == other]

        # An unknown browser identity falls back to the fleet view rather than pretending to be someone.
        unmapped = (await client.get("/api/standup", params={"date": day, "viewer_email": f"none.{sfx}@example.com"})).json()
        assert unmapped["resolved_owner"] is None
        assert {p["owner"] for p in unmapped["people"]} >= {canonical, other}

        assert (await client.get("/api/standup", params={"date": "not-a-date"})).status_code == 422
        assert (await client.get("/api/standup", params={"date": day, "since_hours": 24})).status_code == 422
    finally:
        with db.get_pool().connection() as conn:
            conn.execute("DELETE FROM sprint_items WHERE sprint_number=%s", (sprint_no,))
            conn.execute("DELETE FROM sprints WHERE sprint_number=%s", (sprint_no,))
            conn.execute("DELETE FROM owner_aliases WHERE owner IN (%s, %s)", (canonical, other))
            conn.execute("DELETE FROM agents WHERE agent_id = ANY(%s)", ([agent, other_agent],))
            conn.commit()


@pytest.mark.anyio
async def test_standup_api_defaults_to_today(client):
    from datetime import datetime, timezone

    r = await client.get("/api/standup")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["window_mode"] == "date"
    assert data["date"] == datetime.now(timezone.utc).date().isoformat()
    assert data["since_hours"] == 24
