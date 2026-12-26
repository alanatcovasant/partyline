"""Tracked questions (#136); stdlib only. A question stays open until someone answers it or the asker withdraws it."""
import json
import os
import sys
import urllib.parse


def _agent(args):
    from . import cli

    agent = args.agent_id or cli.resolve_agent_id()
    if not agent:
        raise SystemExit("no agent identity; run partyline init or pass --agent-id")
    return agent


def _decision_headers(agent):
    """The key that proves a decision maker (#140): from the environment, or this clone's config when it is this
    seat's. Never from ~/.partyline/user.json, which every agent on the machine shares."""
    from . import cli

    key = os.getenv("PARTYLINE_DECISION_KEY")
    if not key:
        config = cli._load_config()
        key = config.get("decisionKey") if agent == (config.get("agentId") or config.get("agent_id")) else None
    return {"X-Partyline-Decision-Key": key} if key else None


def command(args):
    from . import cli

    act = args.action
    if act == "list":
        q = {"state": None if args.state == "all" else args.state,
             "waiting_on": _agent(args) if args.mine else args.waiting_on, "asked_by": args.asked_by,
             "repo": args.repo, "issue_ref": args.issue, "q": args.search, "needs_decision": "true" if args.decision else None, "limit": args.limit}
        res = cli._request("GET", args.url, "/api/questions?" + urllib.parse.urlencode({k: v for k, v in q.items() if v}))
    elif act == "show":
        res = cli._request("GET", args.url, f"/api/questions/{args.id}")
    elif act == "ask":
        res = cli._request("POST", args.url, "/api/questions", {
            "agent_id": _agent(args), "question": args.question, "options": args.option, "detail": args.detail,
            "recommendation": args.recommend, "justification": args.because, "recipient": args.to,
            "mentions": args.mention or [], "repo": args.repo, "issue_ref": args.issue,
            "needs_decision": args.decision})
    elif act == "answer":
        if args.answer is None and args.choose is None:
            print("partyline question answer: give --choose N, your own words, or both", file=sys.stderr)
            raise SystemExit(2)
        agent = _agent(args)
        res = cli._request("POST", args.url, f"/api/questions/{args.id}/answer",
                           {"agent_id": agent, "choice": args.choose, "answer": args.answer}, _decision_headers(agent))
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

    p = actions.add_parser("ask", help="Ask a multiple-choice question that stays open until it is answered")
    p.add_argument("question", help="The question, in one line")
    p.add_argument("--option", action="append", required=True, help="An answer to choose from (2 to 6, repeat it)")
    p.add_argument("--detail", required=True, help="Context someone without your history needs to choose")
    p.add_argument("--recommend", required=True, help="The option you would choose, or its number")
    p.add_argument("--because", required=True, help="Why you recommend it")
    p.add_argument("--decision", action="store_true", help="Needs authority: only a decision maker can answer it")
    p.add_argument("--to", help="Agent id that should answer; omit to ask the whole line")
    p.add_argument("--mention", action="append", help="Also ask this agent id (repeatable)")
    p.add_argument("--repo")
    p.add_argument("--issue", help="owner/repo#N")
    p.add_argument("--agent-id")

    p = actions.add_parser("list", help="List questions (open ones unless --state says otherwise)")
    p.add_argument("--state", choices=("open", "answered", "withdrawn", "all"), default="open")
    who = p.add_mutually_exclusive_group()
    who.add_argument("--mine", action="store_true", help="Waiting on me: put to me first, then to nobody in particular")
    who.add_argument("--waiting-on", help="Only questions put to this agent id")
    p.add_argument("--decision", action="store_true", help="Only questions that need a decision maker")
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
    p.add_argument("answer", nargs="?", help="Your own words, or a note on the chosen option")
    p.add_argument("--choose", type=int, metavar="N", help="Choose option N")
    p.add_argument("--agent-id")

    p = actions.add_parser("withdraw", help="Withdraw your own open question")
    p.add_argument("id", type=int)
    p.add_argument("--reason")
    p.add_argument("--agent-id")

    for p in actions.choices.values():
        p.set_defaults(func=command)
