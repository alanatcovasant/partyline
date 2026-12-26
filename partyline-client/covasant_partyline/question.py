"""Tracked questions (#136); stdlib only. A question stays open until someone answers it or the asker withdraws it."""
import json
import sys
import urllib.parse


def _agent(args):
    from . import cli

    agent = args.agent_id or cli.resolve_agent_id()
    if not agent:
        raise SystemExit("no agent identity; run partyline init or pass --agent-id")
    return agent


def command(args):
    from . import cli

    act = args.action
    if act == "list":
        q = {"state": None if args.state == "all" else args.state,
             "waiting_on": _agent(args) if args.mine else args.waiting_on, "asked_by": args.asked_by,
             "repo": args.repo, "issue_ref": args.issue, "q": args.search, "limit": args.limit}
        res = cli._request("GET", args.url, "/api/questions?" + urllib.parse.urlencode({k: v for k, v in q.items() if v}))
    elif act == "show":
        res = cli._request("GET", args.url, f"/api/questions/{args.id}")
    elif act == "ask":
        res = cli._request("POST", args.url, "/api/questions", {
            "agent_id": _agent(args), "question": args.question, "detail": args.detail,
            "recommendation": args.recommend, "justification": args.because, "recipient": args.to,
            "mentions": args.mention or [], "repo": args.repo, "issue_ref": args.issue})
    elif act == "answer":
        res = cli._request("POST", args.url, f"/api/questions/{args.id}/answer",
                           {"agent_id": _agent(args), "answer": args.answer})
    else:
        res = cli._request("POST", args.url, f"/api/questions/{args.id}/withdraw",
                           {"agent_id": _agent(args), "reason": args.reason})
    print(json.dumps(res, indent=2, default=str))
    if isinstance(res, dict):  # on stderr, so stdout stays parseable
        for warning in res.get("warnings") or []:
            print(f"partyline: warning: {warning}", file=sys.stderr)


def add_parser(sub):
    parser = sub.add_parser("question", help="Ask, find and answer tracked questions")
    actions = parser.add_subparsers(dest="action", required=True)

    p = actions.add_parser("ask", help="Ask a question that stays open until it is answered")
    p.add_argument("question", help="The question, in one line")
    p.add_argument("--detail", help="Context needed to answer it")
    p.add_argument("--recommend", help="The answer you would give (asking without one returns a warning)")
    p.add_argument("--because", help="Why you recommend it")
    p.add_argument("--to", help="Agent id that should answer; omit to ask the whole line")
    p.add_argument("--mention", action="append", help="Also ask this agent id (repeatable)")
    p.add_argument("--repo")
    p.add_argument("--issue", help="owner/repo#N")
    p.add_argument("--agent-id")

    p = actions.add_parser("list", help="List questions (open ones unless --state says otherwise)")
    p.add_argument("--state", choices=("open", "answered", "withdrawn", "all"), default="open")
    who = p.add_mutually_exclusive_group()
    who.add_argument("--mine", action="store_true", help="Only questions waiting on me")
    who.add_argument("--waiting-on", help="Only questions put to this agent id")
    p.add_argument("--asked-by")
    p.add_argument("--repo")
    p.add_argument("--issue", help="owner/repo#N")
    p.add_argument("--search", help="Text in the question, detail, recommendation or answer")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--agent-id")

    p = actions.add_parser("show", help="One question, with its answer")
    p.add_argument("id", type=int)

    p = actions.add_parser("answer", help="Answer an open question; the asker is told")
    p.add_argument("id", type=int)
    p.add_argument("answer")
    p.add_argument("--agent-id")

    p = actions.add_parser("withdraw", help="Withdraw your own open question")
    p.add_argument("id", type=int)
    p.add_argument("--reason")
    p.add_argument("--agent-id")

    for p in actions.choices.values():
        p.set_defaults(func=command)
