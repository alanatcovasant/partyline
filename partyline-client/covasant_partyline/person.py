"""The signed-in person and their other names on the line (#142); stdlib only."""
import getpass
import json
import os
import urllib.parse


def command(args):
    from . import cli

    headers = None
    if args.action != "show":
        key = os.getenv("PARTYLINE_DECISION_KEY") or (getpass.getpass("Decision key: ") if args.ask_key else None)
        headers = {"X-Partyline-Decision-Key": key} if key else None
    if args.action == "show":
        res = cli._request("GET", args.url, "/api/people/me")
    elif args.action == "link":
        res = cli._request("POST", args.url, "/api/people/me/names", {"name": args.name}, headers)
    else:
        res = cli._request("DELETE", args.url, "/api/people/me/names?" + urllib.parse.urlencode({"name": args.name}),
                           None, headers)
    print(json.dumps(res, indent=2))


def add_parser(sub):
    parser = sub.add_parser("person", help="Your sign-in identity, and other names linked to it")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("show", help="Who you are signed in as, with your linked names")
    for verb, text in (("link", "Make another name yours: one role, one inbox"), ("unlink", "Undo a link")):
        p = actions.add_parser(verb, help=text)
        p.add_argument("name")
        p.add_argument("--ask-key", action="store_true",
                       help="Prompt for the decision key (needed for decision makers unless PARTYLINE_DECISION_KEY is set)")
    for p in actions.choices.values():
        p.set_defaults(func=command)
