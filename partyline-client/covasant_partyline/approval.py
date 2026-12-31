"""Scoped, expiring approvals that scripts can check (#147); stdlib only."""
import sys
import urllib.parse

from .question import _agent, _decision_headers


def command(args):
    from . import cli

    act = args.action
    if act == "list":
        params = {}
        for k in ("state", "action_name", "target"):
            v = getattr(args, k, None)
            if v:
                params["action" if k == "action_name" else k] = v
        qs = urllib.parse.urlencode(params)
        return cli._print(cli._request("GET", args.url, f"/api/approvals?{qs}" if qs else "/api/approvals"))
    if act == "show":
        return cli._print(cli._request("GET", args.url, f"/api/approvals/{args.id}"))
    if act == "check":
        body = {
            "action": args.action_name,
            "target": args.target,
            "commit_sha": args.commit,
            "approval_id": args.id,
            "used_by": args.used_by,
            "used_note": args.note,
        }
        try:
            res = cli._request("POST", args.url, "/api/approvals/check", body)
        except BaseException as exc:
            print(f"approval check FAILED: {exc}", file=sys.stderr)
            raise SystemExit(1)
        cli._print(res)
        if not isinstance(res, dict) or not res.get("ok"):
            raise SystemExit(1)
        return

    agent = _agent(args)
    if act == "request":
        body = {
            "agent_id": agent,
            "action": args.action_name,
            "target": args.target,
            "commit_sha": args.commit,
            "reason": args.reason,
            "ttl_seconds": args.ttl_seconds,
        }
        return cli._print(cli._request("POST", args.url, "/api/approvals", body))
    if act in ("approve", "deny"):
        proof = _decision_headers(agent)
        body = {
            "agent_id": agent,
            "approve": act == "approve",
            "reason": args.reason,
            "ttl_seconds": getattr(args, "ttl_seconds", None),
        }
        return cli._print(cli._request("POST", args.url, f"/api/approvals/{args.id}/decide", body, proof))
    if act == "withdraw":
        return cli._print(cli._request("POST", args.url, f"/api/approvals/{args.id}/withdraw",
                                       {"agent_id": agent, "reason": args.reason}))
    raise SystemExit(f"partyline: unknown approval action {act}")


def add_parser(sub):
    parser = sub.add_parser("approval", help="Scoped, expiring approvals: request, list, approve, deny, withdraw, check")
    actions = parser.add_subparsers(dest="action", required=True)

    p_req = actions.add_parser("request", help="Request a scoped, expiring approval")
    p_req.add_argument("--action", dest="action_name", required=True)
    p_req.add_argument("--target", required=True)
    p_req.add_argument("--commit")
    p_req.add_argument("--reason")
    p_req.add_argument("--ttl-seconds", type=int, default=14400)
    p_req.add_argument("--agent-id")

    p_list = actions.add_parser("list", help="List approvals")
    p_list.add_argument("--state", choices=("open", "approved", "denied", "withdrawn", "used"))
    p_list.add_argument("--action", dest="action_name")
    p_list.add_argument("--target")

    p_show = actions.add_parser("show", help="Show one approval")
    p_show.add_argument("id", type=int)

    for verb in ("approve", "deny"):
        p = actions.add_parser(verb, help=f"{verb.capitalize()} an approval (decision maker proof required)")
        p.add_argument("id", type=int)
        p.add_argument("--reason")
        if verb == "approve":
            p.add_argument("--ttl-seconds", type=int)
        p.add_argument("--agent-id")

    p_wd = actions.add_parser("withdraw", help="Withdraw an open or unused approval")
    p_wd.add_argument("id", type=int)
    p_wd.add_argument("--reason")
    p_wd.add_argument("--agent-id")

    p_chk = actions.add_parser("check", help="Atomically check and consume an approval (exits 0 only if valid)")
    p_chk.add_argument("--action", dest="action_name", required=True)
    p_chk.add_argument("--target", required=True)
    p_chk.add_argument("--commit")
    p_chk.add_argument("--id", type=int)
    p_chk.add_argument("--used-by")
    p_chk.add_argument("--note")

    for p in actions.choices.values():
        p.set_defaults(func=command)
