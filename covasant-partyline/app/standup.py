"""Daily Scrum rollup (Phase 1, #28): per-person status from recorded Partyline facts.

Zero new tables. Everything is read from agents (owner mapping), progress_tasks,
sprint_items, live claims, blocked/escalation messages, the validation queue's
latest runs, and active event_subscriptions. Work is rolled up by owner -> issue,
never as a raw event stream, and `queued` progress tasks are excluded (backlog
noise). No activity scoring: only shipped, in-flight, blocked, and waiting-on.
Phase 2 (owner_aliases, human notes, Teams digest) is intentionally out of scope.
"""
from __future__ import annotations

MAX_SINCE_HOURS = 720


def _person_for(agent_id: str | None, sprint_owner: str | None, agent_owner: dict, owners: set) -> str | None:
    if agent_id and agent_id in agent_owner:
        return agent_owner[agent_id]
    if sprint_owner:
        if sprint_owner in agent_owner:
            return agent_owner[sprint_owner]
        if sprint_owner in owners:
            return sprint_owner
    return None


def standup(since_hours: int = 24, owner: str | None = None, sprint: int | None = None) -> dict:
    from . import db

    if not (1 <= since_hours <= MAX_SINCE_HOURS):
        raise ValueError(f"since_hours must be between 1 and {MAX_SINCE_HOURS}")
    with db.get_pool().connection() as conn:
        agents = conn.execute("SELECT agent_id, owner FROM agents ORDER BY owner, agent_id").fetchall()
        agent_owner = {a["agent_id"]: a["owner"] for a in agents}
        owners = set(agent_owner.values())
        people: dict[str, dict] = {}

        def card(person: str) -> dict:
            if person not in people:
                people[person] = {
                    "owner": person,
                    "agents": sorted(a for a, o in agent_owner.items() if o == person),
                    "completed": [], "in_flight": [], "blocked": [], "waiting_on": [],
                    "human_note": None,
                }
            return people[person]

        for person in sorted(owners):
            if owner is None or person == owner:
                card(person)

        seen: set = set()

        def add(person: str | None, section: str, kind: str, key: str, entry: dict) -> None:
            if not person or (owner is not None and person != owner):
                return
            dedupe = (person, section, kind, key)
            if dedupe in seen:
                return
            seen.add(dedupe)
            card(person)[section].append(entry)

        def at(value) -> str | None:
            return value.isoformat() if value is not None else None

        # Progress tasks: done ships, active flies, blocked blocks. Queued is backlog noise.
        for r in conn.execute(
            """SELECT t.id, t.title, t.summary, t.status, t.agent_id, t.issue_ref, t.updated_at, a.owner
                 FROM progress_tasks t JOIN agents a ON a.agent_id = t.agent_id
                WHERE t.status IN ('done', 'active', 'blocked')
                  AND (t.status <> 'done' OR t.updated_at >= now() - make_interval(hours => %s))
                ORDER BY t.updated_at DESC LIMIT 500""", (since_hours,)).fetchall():
            section = {"done": "completed", "active": "in_flight", "blocked": "blocked"}[r["status"]]
            add(r["owner"], section, "progress", str(r["id"]), {
                "kind": "progress", "title": r["title"], "summary": r["summary"],
                "issue_ref": r["issue_ref"], "agent_id": r["agent_id"], "at": at(r["updated_at"])})

        # Sprint items: validated closures ship; stages 1a-1d are in flight.
        sprint_clause, sprint_args = "", []
        if sprint is not None:
            sprint_clause = " AND sprint_number = %s"
            sprint_args = [sprint]
        for r in conn.execute(
            f"""SELECT sprint_number, repo, issue_number, title, stage, points, owner, updated_at
                  FROM sprint_items
                 WHERE (stage = '2' AND updated_at >= now() - make_interval(hours => %s)
                        OR stage IN ('1a', '1b', '1c', '1d'))
                   {sprint_clause}
                 ORDER BY updated_at DESC LIMIT 500""", [since_hours, *sprint_args]).fetchall():
            person = _person_for(None, r["owner"], agent_owner, owners)
            ref = f"{r['repo']}#{r['issue_number']}"
            entry = {"kind": "sprint", "title": r["title"] or ref, "issue_ref": ref,
                     "stage": r["stage"], "points": r["points"] or 0, "at": at(r["updated_at"])}
            add(person, "completed" if r["stage"] == "2" else "in_flight", "sprint", ref, entry)

        # Live claims are work in hand.
        for r in conn.execute(
            """SELECT c.resource_path, c.resource_type, c.agent_id, c.created_at, a.owner
                 FROM claims c JOIN agents a ON a.agent_id = c.agent_id
                WHERE c.expires_at > now() ORDER BY c.created_at DESC LIMIT 500""").fetchall():
            add(r["owner"], "in_flight", "claim", r["resource_path"], {
                "kind": "claim", "title": r["resource_path"], "resource_type": r["resource_type"],
                "agent_id": r["agent_id"], "at": at(r["created_at"])})

        # Blocked / escalation messages inside the window.
        for r in conn.execute(
            """SELECT m.id, m.agent_id, m.summary, m.payload, m.issue_ref, m.created_at, a.owner
                 FROM messages m JOIN agents a ON a.agent_id = m.agent_id
                WHERE m.message_type IN ('blocked', 'escalation')
                  AND m.created_at >= now() - make_interval(hours => %s)
                ORDER BY m.created_at DESC LIMIT 200""", (since_hours,)).fetchall():
            add(r["owner"], "blocked", "message", str(r["id"]), {
                "kind": "message", "title": r["summary"] or (r["payload"] or "")[:140],
                "issue_ref": r["issue_ref"], "agent_id": r["agent_id"], "at": at(r["created_at"])})

        # Validation queue, latest run per item only: executed PASS ships, FAIL/inconclusive blocks.
        for r in conn.execute(
            """SELECT i.issue_ref, i.target, r.exit_code, r.executed, r.agent_id, r.created_at, a.owner
                 FROM vq_items i
                 JOIN LATERAL (SELECT * FROM vq_runs WHERE item_id = i.id ORDER BY id DESC LIMIT 1) r ON true
                 JOIN agents a ON a.agent_id = r.agent_id
                WHERE r.created_at >= now() - make_interval(hours => %s)
                ORDER BY r.created_at DESC LIMIT 200""", (since_hours,)).fetchall():
            entry = {"kind": "vq", "title": r["issue_ref"], "issue_ref": r["issue_ref"],
                     "target": r["target"], "agent_id": r["agent_id"], "at": at(r["created_at"])}
            if r["exit_code"] == 0 and r["executed"]:
                add(r["owner"], "completed", "vq", r["issue_ref"] + "@" + r["target"], entry)
            elif r["exit_code"] in (1, 2):
                entry["result"] = "failed" if r["exit_code"] == 1 else "inconclusive"
                add(r["owner"], "blocked", "vq", r["issue_ref"] + "@" + r["target"], entry)

        # Active subscriptions say exactly what an agent is waiting on.
        for r in conn.execute(
            """SELECT s.id, s.agent_id, s.event_type, s.filter, s.note, s.created_at, a.owner
                 FROM event_subscriptions s JOIN agents a ON a.agent_id = s.agent_id
                WHERE s.status = 'active' AND s.expires_at > now()
                ORDER BY s.created_at DESC LIMIT 500""").fetchall():
            add(r["owner"], "waiting_on", "subscription", str(r["id"]), {
                "kind": "subscription", "title": r["event_type"], "event_type": r["event_type"],
                "filter": r["filter"], "note": r["note"], "agent_id": r["agent_id"], "at": at(r["created_at"])})

        window_start = conn.execute(
            "SELECT now() - make_interval(hours => %s) AS t", (since_hours,)).fetchone()["t"]

    result_people = sorted(people.values(), key=lambda p: p["owner"])
    totals = {
        "people": len(result_people),
        "agents": sum(len(p["agents"]) for p in result_people),
        "shipped_points": sum(e.get("points", 0) for p in result_people for e in p["completed"] if e["kind"] == "sprint"),
        "completed": sum(len(p["completed"]) for p in result_people),
        "in_flight": sum(len(p["in_flight"]) for p in result_people),
        "open_blockers": sum(len(p["blocked"]) for p in result_people),
        "waiting_on": sum(len(p["waiting_on"]) for p in result_people),
    }
    return {"since_hours": since_hours, "window_start": at(window_start), "sprint": sprint,
            "totals": totals, "people": result_people}
