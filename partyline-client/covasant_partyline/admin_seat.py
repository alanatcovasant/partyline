"""Admin seat controls (#143): list, edit, retire, restore, block, unblock, release-claim; stdlib only."""
import urllib.parse

from .question import _agent, _decision_headers


def command(args):
    from . import cli

    act = args.action
    if act == "list":
        params = {}
        if not args.active_only:
            params["include_retired"] = "true"
        else:
            params["include_retired"] = "false"
        for key in ("q", "owner", "repo", "state"):
            val = getattr(args, key, None)
            if val:
                params[key] = val
        qs = urllib.parse.urlencode(params)
        return cli._print(cli._request("GET", args.url, f"/api/admin/seats?{qs}"))

    agent = _agent(args)
    proof = _decision_headers(agent)
    seat = urllib.parse.quote(args.seat, safe="")

    if act == "edit":
        body = {"agent_id": agent, "display_name": args.display_name, "owner": args.owner, "reason": args.reason}
        return cli._print(cli._request("PATCH", args.url, f"/api/admin/seats/{seat}", body, proof))
    if act in ("retire", "restore", "block", "unblock"):
        body = {"agent_id": agent, "reason": args.reason}
        return cli._print(cli._request("POST", args.url, f"/api/admin/seats/{seat}/{act}", body, proof))
    if act == "release-claim":
        body = {
            "agent_id": agent,
            "resource_path": args.resource_path,
            "claim_id": args.claim_id,
            "reason": args.reason,
        }
        return cli._print(cli._request("POST", args.url, f"/api/admin/seats/{seat}/release-claim", body, proof))
    raise SystemExit(f"partyline: unknown admin-seat action {act}")


def add_parser(sub):
    parser = sub.add_parser("admin-seat", help="Admin seat controls: list, edit, retire, restore, block, unblock, release-claim")
    actions = parser.add_subparsers(dest="action", required=True)

    p_list = actions.add_parser("list", help="List seats with owner, repo, last seen, roles, claims, and open questions")
    p_list.add_argument("--active-only", action="store_true", help="Exclude retired seats")
    p_list.add_argument("--q", help="Search agent_id, display_name, owner, or repo")
    p_list.add_argument("--owner")
    p_list.add_argument("--repo")
    p_list.add_argument("--state", choices=("active", "retired", "blocked"))

    p_edit = actions.add_parser("edit", help="Edit a seat's display name and/or owner")
    p_edit.add_argument("seat")
    p_edit.add_argument("--display-name")
    p_edit.add_argument("--owner")

    for verb, text in (
        ("retire", "Retire a seat (hide, block addressing, release claims, surface open questions)"),
        ("restore", "Restore a retired seat"),
        ("block", "Block a seat from posting, claiming, and answering"),
        ("unblock", "Unblock a blocked seat"),
    ):
        p = actions.add_parser(verb, help=text)
        p.add_argument("seat")

    p_rel = actions.add_parser("release-claim", help="Release another seat's claim")
    p_rel.add_argument("seat")
    p_rel.add_argument("--path", dest="resource_path", help="Claim resource_path")
    p_rel.add_argument("--claim-id", help="Claim UUID")

    for verb in ("edit", "retire", "restore", "block", "unblock", "release-claim"):
        actions.choices[verb].add_argument("--reason", help="Why (required for block)")
        actions.choices[verb].add_argument("--agent-id")
    for p in actions.choices.values():
        p.set_defaults(func=command)
