"""`partyline standup`: per-person Daily Scrum rollup from the server aggregation (#28)."""
import json
import urllib.parse


def parse_since(text: str) -> int:
    """Parse `--since 48h` (or a bare hour count) into hours."""
    t = text.strip().lower()
    if t.endswith("h"):
        t = t[:-1]
    hours = int(t)
    if not (1 <= hours <= 720):
        raise ValueError("since must be between 1h and 720h")
    return hours


def to_markdown(data: dict) -> str:
    lines = [f"# Daily standup — last {data['since_hours']}h", ""]
    totals = data["totals"]
    lines.append(
        f"Fleet: {totals['people']} people, {totals['agents']} agents, "
        f"{totals['shipped_points']} shipped points, {totals['open_blockers']} open blockers, "
        f"{totals['waiting_on']} waiting on events.")
    for person in data["people"]:
        lines += ["", f"## {person['owner']} ({len(person['agents'])} agents)"]
        for heading, key in (("Completed", "completed"), ("In Flight", "in_flight"),
                             ("Blocked", "blocked"), ("Waiting On", "waiting_on")):
            entries = person[key]
            lines.append(f"### {heading}")
            if not entries:
                lines.append("- —")
            for e in entries:
                ref = f" ({e['issue_ref']})" if e.get("issue_ref") else ""
                lines.append(f"- [{e['kind']}] {e.get('title') or e.get('summary') or ''}{ref}")
    return "\n".join(lines) + "\n"


def command(args):
    from . import cli

    hours = parse_since(args.since) if args.since else args.since_hours
    q = {"since_hours": hours}
    if args.owner:
        q["owner"] = args.owner
    if args.sprint:
        q["sprint"] = args.sprint
    data = cli._request("GET", args.url, "/api/standup?" + urllib.parse.urlencode(q))
    if args.markdown:
        print(to_markdown(data), end="")
    else:
        print(json.dumps(data, indent=2, default=str))
    return data


def add_parser(sub):
    p = sub.add_parser("standup", help="Daily Scrum: per-person shipped / in-flight / blocked rollup")
    p.add_argument("--owner", help="Only this person (agents.owner)")
    p.add_argument("--since", help="Lookback window, e.g. 48h (default 24h)")
    p.add_argument("--since-hours", type=int, default=24, help="Lookback window in hours (1-720)")
    p.add_argument("--sprint", type=int, help="Limit sprint items to this sprint number")
    p.add_argument("--markdown", action="store_true", help="Render copy-paste Markdown instead of JSON")
    p.set_defaults(func=command)
