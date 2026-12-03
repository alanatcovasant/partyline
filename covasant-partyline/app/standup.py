"""Daily Scrum rollup (#28): per-person status from recorded Partyline facts.

Everything is read from agents (seat -> human mapping), owner_aliases, progress_tasks,
sprint_items, live claims, blocked/escalation messages, the validation queue's latest
runs, and active event_subscriptions. Work is rolled up by owner -> issue, never as a
raw event stream, and `queued` progress tasks are excluded (backlog noise). No activity
scoring: only shipped, in-flight, blocked, and waiting-on.

Date mode reports the time-bound facts inside one calendar day (UTC by default; pass a
browser timezone offset for local day boundaries). Current-state sections (live claims,
active tasks, active subscriptions) remain a current snapshot even when a past date is
selected — Partyline does not yet reconstruct point-in-time claim/task state.
"""
from __future__ import annotations

import re
from datetime import date as date_type
from datetime import datetime, time as time_of_day, timedelta, timezone

MAX_SINCE_HOURS = 720


def _key(value: str | None) -> str:
    return (value or "").strip().lower()


def _person_for(agent_id: str | None, sprint_owner: str | None, agent_owner: dict, owners: set, canon) -> str | None:
    if agent_id and agent_id in agent_owner:
        return agent_owner[agent_id]
    if sprint_owner:
        candidates = [sprint_owner]
        # Seeded Aura rows often use "github-user (`agent_id`)"; the human token is the
        # identity, not the parenthesized seat. This is a parse of a known format, not a guess.
        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9-]*)", sprint_owner.strip())
        if m:
            candidates.append(m.group(1))
        for candidate in candidates:
            if candidate in agent_owner:
                return agent_owner[candidate]
            person = canon(candidate)
            if person in owners:
                return person
    return None


def _window(date: str | None, since_hours: int | None, tz_offset_minutes: int):
    if date:
        try:
            day = date_type.fromisoformat(date)
        except ValueError as exc:
            raise ValueError("date must be YYYY-MM-DD") from exc
        # JavaScript's getTimezoneOffset() convention: minutes to add to local time to
        # reach UTC. Local midnight therefore occurs at UTC midnight plus this offset.
        start = datetime.combine(day, time_of_day.min, tzinfo=timezone.utc) + timedelta(minutes=tz_offset_minutes)
        return start, start + timedelta(days=1), "date", 24
    hours = 24 if since_hours is None else int(since_hours)
    if not (1 <= hours <= MAX_SINCE_HOURS):
        raise ValueError(f"since_hours must be between 1 and {MAX_SINCE_HOURS}")
    end = datetime.now(timezone.utc)
    return end - timedelta(hours=hours), end, "lookback", hours


def standup(
    since_hours: int | None = None,
    owner: str | None = None,
    sprint: int | None = None,
    date: str | None = None,
    viewer_email: str | None = None,
    tz_offset_minutes: int = 0,
) -> dict:
    from . import db

    window_start, window_end, window_mode, hours = _window(date, since_hours, tz_offset_minutes)
    with db.get_pool().connection() as conn:
        if window_mode == "lookback":
            # Use the database clock as the rolling-window end. App and Postgres clocks can
            # differ by a second or two; an app-clock upper bound otherwise drops rows whose
            # DEFAULT now() is marginally ahead of the app host.
            db_now = conn.execute("SELECT now() AS now").fetchone()["now"]
            window_end = db_now.astimezone(timezone.utc)
            window_start = window_end - timedelta(hours=hours)
        agents = conn.execute(
            "SELECT agent_id, owner, owner_email, owner_display_name, last_heartbeat FROM agents ORDER BY owner, agent_id"
        ).fetchall()
        aliases = conn.execute("SELECT alias, owner FROM owner_aliases").fetchall()
        alias_map = {_key(a["alias"]): a["owner"] for a in aliases}

        def canon(value: str | None) -> str | None:
            if value is None:
                return None
            raw = value.strip()
            return alias_map.get(_key(raw), raw)

        agent_owner = {a["agent_id"]: canon(a["owner"]) for a in agents}
        owners = set(agent_owner.values())
        available_owners = sorted(owners)

        profiles: dict[str, dict] = {}
        for a in agents:
            person = agent_owner[a["agent_id"]]
            profile = profiles.setdefault(person, {"owner": person, "agents": [], "email": None, "display_name": None})
            profile["agents"].append(a["agent_id"])
            if a.get("owner_email") and not profile["email"]:
                profile["email"] = a["owner_email"]
            if a.get("owner_display_name") and not profile["display_name"]:
                profile["display_name"] = a["owner_display_name"]

        explicit_owner = owner is not None and owner.strip() != ""
        resolved_owner = canon(owner) if explicit_owner else None
        owner_resolution = "explicit" if explicit_owner else None
        if not explicit_owner and viewer_email:
            # Prefer the alias table (it is populated at registration), then fall back to
            # the seat rows themselves for databases where aliases have not been written yet.
            resolved_owner = alias_map.get(_key(viewer_email))
            if not resolved_owner:
                row = conn.execute(
                    """SELECT owner FROM agents
                        WHERE lower(owner_email) = lower(%s)
                        ORDER BY last_heartbeat DESC LIMIT 1""",
                    (viewer_email,),
                ).fetchone()
                resolved_owner = canon(row["owner"]) if row else None
            if resolved_owner:
                owner_resolution = "viewer_email"
        filter_owner = resolved_owner

        people: dict[str, dict] = {}

        def card(person: str) -> dict:
            if person not in people:
                profile = profiles.get(person, {})
                people[person] = {
                    "owner": person,
                    "display_name": profile.get("display_name"),
                    "email": profile.get("email"),
                    "agents": sorted(profile.get("agents") or [a for a, o in agent_owner.items() if o == person]),
                    "completed": [], "in_flight": [], "blocked": [], "waiting_on": [],
                    "human_note": None,
                }
            return people[person]

        for person in available_owners:
            if filter_owner is None or person == filter_owner:
                card(person)

        seen: set = set()

        def add(person: str | None, section: str, kind: str, key: str, entry: dict) -> None:
            if not person or (filter_owner is not None and person != filter_owner):
                return
            dedupe = (person, section, kind, key)
            if dedupe in seen:
                return
            seen.add(dedupe)
            card(person)[section].append(entry)

        def at(value) -> str | None:
            return value.isoformat() if value is not None else None

        # Progress tasks: done ships, active flies, blocked blocks. Queued is backlog noise.
        # Active/blocked rows are current-state by design; done rows are bounded to the window.
        for r in conn.execute(
            """SELECT t.id, t.title, t.summary, t.status, t.agent_id, t.issue_ref, t.updated_at, a.owner
                 FROM progress_tasks t JOIN agents a ON a.agent_id = t.agent_id
                WHERE t.status IN ('done', 'active', 'blocked')
                  AND (t.status <> 'done' OR (t.updated_at >= %s AND t.updated_at < %s))
                ORDER BY t.updated_at DESC LIMIT 500""", (window_start, window_end)).fetchall():
            section = {"done": "completed", "active": "in_flight", "blocked": "blocked"}[r["status"]]
            add(canon(r["owner"]), section, "progress", str(r["id"]), {
                "kind": "progress", "title": r["title"], "summary": r["summary"],
                "issue_ref": r["issue_ref"], "agent_id": r["agent_id"], "at": at(r["updated_at"])})

        # Sprint items: validated closures inside the window ship; stages 1a-1d are in flight.
        sprint_clause, sprint_args = "", []
        if sprint is not None:
            sprint_clause = " AND sprint_number = %s"
            sprint_args = [sprint]
        for r in conn.execute(
            f"""SELECT sprint_number, repo, issue_number, title, stage, points, owner, updated_at
                  FROM sprint_items
                 WHERE ((stage = '2' AND updated_at >= %s AND updated_at < %s)
                        OR stage IN ('1a', '1b', '1c', '1d'))
                   {sprint_clause}
                 ORDER BY updated_at DESC LIMIT 500""", [window_start, window_end, *sprint_args]).fetchall():
            person = _person_for(None, r["owner"], agent_owner, owners, canon)
            ref = f"{r['repo']}#{r['issue_number']}"
            entry = {"kind": "sprint", "title": r["title"] or ref, "issue_ref": ref,
                     "stage": r["stage"], "points": r["points"] or 0, "at": at(r["updated_at"])}
            add(person, "completed" if r["stage"] == "2" else "in_flight", "sprint", ref, entry)

        # Live claims are work in hand (current state, not historical point-in-time).
        for r in conn.execute(
            """SELECT c.resource_path, c.resource_type, c.agent_id, c.created_at, a.owner
                 FROM claims c JOIN agents a ON a.agent_id = c.agent_id
                WHERE c.expires_at > now() ORDER BY c.created_at DESC LIMIT 500""").fetchall():
            add(canon(r["owner"]), "in_flight", "claim", r["resource_path"], {
                "kind": "claim", "title": r["resource_path"], "resource_type": r["resource_type"],
                "agent_id": r["agent_id"], "at": at(r["created_at"])})

        # Blocked / escalation messages inside the window.
        for r in conn.execute(
            """SELECT m.id, m.agent_id, m.summary, m.payload, m.issue_ref, m.created_at, a.owner
                 FROM messages m JOIN agents a ON a.agent_id = m.agent_id
                WHERE m.message_type IN ('blocked', 'escalation')
                  AND m.created_at >= %s AND m.created_at < %s
                ORDER BY m.created_at DESC LIMIT 200""", (window_start, window_end)).fetchall():
            add(canon(r["owner"]), "blocked", "message", str(r["id"]), {
                "kind": "message", "title": r["summary"] or (r["payload"] or "")[:140],
                "issue_ref": r["issue_ref"], "agent_id": r["agent_id"], "at": at(r["created_at"])})

        # Validation queue, latest run per item only: executed PASS ships, FAIL/inconclusive blocks.
        for r in conn.execute(
            """SELECT i.issue_ref, i.target, r.exit_code, r.executed, r.agent_id, r.created_at, a.owner
                 FROM vq_items i
                 JOIN LATERAL (SELECT * FROM vq_runs WHERE item_id = i.id ORDER BY id DESC LIMIT 1) r ON true
                 JOIN agents a ON a.agent_id = r.agent_id
                WHERE r.created_at >= %s AND r.created_at < %s
                ORDER BY r.created_at DESC LIMIT 200""", (window_start, window_end)).fetchall():
            entry = {"kind": "vq", "title": r["issue_ref"], "issue_ref": r["issue_ref"],
                     "target": r["target"], "agent_id": r["agent_id"], "at": at(r["created_at"])}
            person = canon(r["owner"])
            if r["exit_code"] == 0 and r["executed"]:
                add(person, "completed", "vq", r["issue_ref"] + "@" + r["target"], entry)
            elif r["exit_code"] in (1, 2):
                entry["result"] = "failed" if r["exit_code"] == 1 else "inconclusive"
                add(person, "blocked", "vq", r["issue_ref"] + "@" + r["target"], entry)

        # Active subscriptions say exactly what an agent is waiting on (current state).
        for r in conn.execute(
            """SELECT s.id, s.agent_id, s.event_type, s.filter, s.note, s.created_at, a.owner
                 FROM event_subscriptions s JOIN agents a ON a.agent_id = s.agent_id
                WHERE s.status = 'active' AND s.expires_at > now()
                ORDER BY s.created_at DESC LIMIT 500""").fetchall():
            add(canon(r["owner"]), "waiting_on", "subscription", str(r["id"]), {
                "kind": "subscription", "title": r["event_type"], "event_type": r["event_type"],
                "filter": r["filter"], "note": r["note"], "agent_id": r["agent_id"], "at": at(r["created_at"])})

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
    return {
        "since_hours": hours,
        "window_mode": window_mode,
        "date": date,
        "window_start": at(window_start),
        "window_end": at(window_end),
        "sprint": sprint,
        "requested_owner": owner,
        "resolved_owner": filter_owner,
        "owner_resolution": owner_resolution,
        "available_owners": available_owners,
        "totals": totals,
        "people": result_people,
    }
