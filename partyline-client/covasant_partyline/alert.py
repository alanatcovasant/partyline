"""External Teams webhook alert rules (#145); stdlib only."""
import urllib.parse

from .question import _agent, _decision_headers


def command(args):
    from . import cli

    act = args.action
    if act == "failures":
        return cli._print(cli._request("GET", args.url, f"/api/alerts/failures?limit={args.limit}"))

    agent = _agent(args)
    target = urllib.parse.quote(args.seat or agent, safe="")
    proof = _decision_headers(agent)
    if act == "get":
        qs = urllib.parse.urlencode({"agent_id": agent})
        return cli._print(cli._request("GET", args.url, f"/api/alerts/rules/{target}?{qs}", headers=proof))
    if act == "set":
        body = {
            "agent_id": agent,
            "enabled": not args.disable,
            "scope": args.scope,
            "delay_seconds": args.delay_seconds,
            "reminder_seconds": args.reminder_seconds,
            "webhook_url": args.webhook_url,
        }
        return cli._print(cli._request("PUT", args.url, f"/api/alerts/rules/{target}", body, proof))
    if act == "test":
        body = {"agent_id": agent, "seat": args.seat, "webhook_url": args.webhook_url}
        return cli._print(cli._request("POST", args.url, "/api/alerts/test", body, proof))
    raise SystemExit(f"partyline: unknown alert action {act}")


def add_parser(sub):
    parser = sub.add_parser("alert", help="Teams webhook alert rules for decision makers (#145)")
    actions = parser.add_subparsers(dest="action", required=True)

    p_get = actions.add_parser("get", help="Read your alert rule")
    p_get.add_argument("seat", nargs="?")
    p_get.add_argument("--agent-id")

    p_set = actions.add_parser("set", help="Update your alert rule")
    p_set.add_argument("seat", nargs="?")
    p_set.add_argument("--disable", action="store_true")
    p_set.add_argument("--scope", choices=("decisions", "all"), default="decisions")
    p_set.add_argument("--delay-seconds", type=int, default=0)
    p_set.add_argument("--reminder-seconds", type=int)
    p_set.add_argument("--webhook-url")
    p_set.add_argument("--agent-id")

    p_test = actions.add_parser("test", help="Send a test Teams webhook alert")
    p_test.add_argument("seat", nargs="?")
    p_test.add_argument("--webhook-url")
    p_test.add_argument("--agent-id")

    p_fail = actions.add_parser("failures", help="List failed alert deliveries (admins)")
    p_fail.add_argument("--limit", type=int, default=50)

    for p in actions.choices.values():
        p.set_defaults(func=command)
