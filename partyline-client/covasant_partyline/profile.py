"""Personal settings and private contact details (#144); stdlib only."""
import urllib.parse

from .question import _agent, _decision_headers


def command(args):
    from . import cli

    agent = _agent(args)
    target = urllib.parse.quote(args.seat or agent, safe="")
    proof = _decision_headers(agent)
    act = args.action
    if act == "get":
        qs = urllib.parse.urlencode({"agent_id": agent})
        return cli._print(cli._request("GET", args.url, f"/api/profiles/{target}?{qs}", headers=proof))
    if act == "delete":
        qs = urllib.parse.urlencode({"agent_id": agent})
        return cli._print(cli._request("DELETE", args.url, f"/api/profiles/{target}?{qs}", headers=proof))
    if act == "set":
        body = {"agent_id": agent}
        for key in ("theme", "email", "teams", "mobile", "timezone", "quiet_hours_start", "quiet_hours_end", "preferred_channel"):
            val = getattr(args, key, None)
            if val is not None:
                body[key] = val
        return cli._print(cli._request("PUT", args.url, f"/api/profiles/{target}", body, proof))
    raise SystemExit(f"partyline: unknown profile action {act}")


def add_parser(sub):
    parser = sub.add_parser("profile", help="Personal settings (theme and private contact details)")
    actions = parser.add_subparsers(dest="action", required=True)

    for verb, text in (
        ("get", "Read your own (or, as an admin, another seat's) profile"),
        ("delete", "Delete your own (or, as an admin, another seat's) profile"),
    ):
        p = actions.add_parser(verb, help=text)
        p.add_argument("seat", nargs="?", help="Target seat/person (defaults to yourself)")

    p_set = actions.add_parser("set", help="Save theme and/or private contact details")
    p_set.add_argument("seat", nargs="?", help="Target seat/person (defaults to yourself)")
    p_set.add_argument("--theme", choices=("light", "dark", "system"))
    p_set.add_argument("--email")
    p_set.add_argument("--teams")
    p_set.add_argument("--mobile")
    p_set.add_argument("--timezone")
    p_set.add_argument("--quiet-hours-start", dest="quiet_hours_start")
    p_set.add_argument("--quiet-hours-end", dest="quiet_hours_end")
    p_set.add_argument("--preferred-channel", dest="preferred_channel", choices=("dashboard", "email", "teams", "mobile"))

    for p in actions.choices.values():
        p.add_argument("--agent-id")
        p.set_defaults(func=command)
