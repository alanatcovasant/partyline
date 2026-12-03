"""`partyline standup`: per-person Daily Scrum rollup from the server aggregation (#28)."""
import json
import sys
import urllib.parse
from datetime import date as date_type
from datetime import datetime


def parse_since(text: str) -> int:
    """Parse `--since 48h` (or a bare hour count) into hours."""
    t = text.strip().lower()
    if t.endswith("h"):
        t = t[:-1]
    hours = int(t)
    if not (1 <= hours <= 720):
        raise ValueError("since must be between 1h and 720h")
    return hours


def parse_date(text: str) -> str:
    """Validate YYYY-MM-DD and return the canonical ISO date."""
    try:
        return date_type.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise ValueError("date must be YYYY-MM-DD") from exc


def local_tz_offset_minutes() -> int:
    """JavaScript-convention local timezone offset (minutes to add to local time for UTC)."""
    offset = datetime.now().astimezone().utcoffset()
    return int(-(offset.total_seconds() if offset else 0) // 60)


def to_markdown(data: dict) -> str:
    if data.get("window_mode") == "date" and data.get("date"):
        lines = [f"# Daily standup — {data['date']}", ""]
    else:
        lines = [f"# Daily standup — last {data['since_hours']}h", ""]
    totals = data["totals"]
    lines.append(
        f"Fleet: {totals['people']} people, {totals['agents']} agents, "
        f"{totals['shipped_points']} shipped points, {totals['open_blockers']} open blockers, "
        f"{totals['waiting_on']} waiting on events.")
    for person in data["people"]:
        lines += ["", f"## {person['owner']} ({len(person['agents'])} agents)"]
        for heading, key in (("Completed", "completed"), ("In Flight (current)", "in_flight"),
                             ("Blocked", "blocked"), ("Waiting On (current)", "waiting_on")):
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

    try:
        hours = parse_since(args.since) if args.since else args.since_hours
    except ValueError as exc:
        raise SystemExit(f"standup: {exc}") from exc
    if args.date and hours:
        raise SystemExit("standup: pass either --date or --since/--since-hours, not both")
    q = {}
    if hours:
        q["since_hours"] = hours
    else:
        try:
            day = parse_date(args.date) if args.date else date_type.today().isoformat()
        except ValueError as exc:
            raise SystemExit(f"standup: {exc}") from exc
        q["date"] = day
        q["tz_offset_minutes"] = local_tz_offset_minutes()
    if not args.all:
        owner = args.owner or cli.resolve_owner(cfg=cli._load_config())
        if owner:
            q["owner"] = owner
    elif args.owner:
        raise SystemExit("standup: --all and --owner are mutually exclusive")
    if args.sprint:
        q["sprint"] = args.sprint
    data = cli._request("GET", args.url, "/api/standup?" + urllib.parse.urlencode(q))
    if args.markdown:
        print(to_markdown(data), end="")
    else:
        print(json.dumps(data, indent=2, default=str))
    if not args.all and "owner" not in q:
        print("standup: no owner in .partyline/config.json or ~/.partyline/user.json; showed all people", file=sys.stderr)
    return data


def add_parser(sub):
    p = sub.add_parser("standup", help="Daily Scrum: per-person shipped / in-flight / blocked rollup")
    p.add_argument("--owner", help="Only this person (default: owner from .partyline/config.json or user config)")
    p.add_argument("--all", action="store_true", help="Show all people instead of defaulting to the configured owner")
    p.add_argument("--date", help="Calendar day to report, YYYY-MM-DD (default: today)")
    p.add_argument("--since", help="Rolling lookback window, e.g. 48h (overrides the default day view)")
    p.add_argument("--since-hours", type=int, help="Rolling lookback window in hours (1-720)")
    p.add_argument("--sprint", type=int, help="Limit sprint items to this sprint number")
    p.add_argument("--markdown", action="store_true", help="Render copy-paste Markdown instead of JSON")
    p.set_defaults(func=command)
