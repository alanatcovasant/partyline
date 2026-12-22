"""Work-queue commands (phase 2, slice 1); stdlib only. See docs/PROPOSAL_Unified_Work_Queue_2026-11-03.md.

`queue sync` reads a repo's open issues with the caller's own `gh` login and pushes them to Partyline's
read-through mirror (client-pushed sync, option A). `work next` atomically claims the best ready issue in
scope (or resumes this seat's own); `--github` also leaves the visible claim marks in GitHub.
"""
import json
import sys
import urllib.parse

LIMIT = 1000
# recently-closed issues ride along on every sync (bounded), so closures reach the mirror without waiting
# for a complete sync (#86): the upsert writes gh_state='closed' for them outright.
CLOSED_LIMIT = 250
FIELDS = "number,title,url,state,labels,assignees,createdAt,updatedAt"
# `work next` re-checks each claimed member against GitHub before accepting it; each stale pull removes at
# least one mirror-closed member, so the loop is bounded — the cap only guards a pathological mirror.
NEXT_VERIFY_ROUNDS = 12


def _out(data):
    print(json.dumps(data, indent=2, default=str))


def _agent(args):
    from . import cli

    agent = args.agent_id or cli.resolve_agent_id()
    if not agent:
        raise SystemExit("no agent identity; run partyline init or pass --agent-id")
    return agent


def _flat(i: dict) -> dict:
    return {"number": i["number"], "title": i["title"], "url": i.get("url"), "state": i.get("state", "open").lower(),
            "labels": [x["name"] for x in i.get("labels") or []],
            "assignees": [x["login"] for x in i.get("assignees") or []],
            "created_at": i.get("createdAt"), "updated_at": i.get("updatedAt")}


def fetch_issues(gh, repo: str, limit: int = LIMIT, closed_limit: int = CLOSED_LIMIT) -> dict:
    """Open issues of one repo plus the acting login — and recently CLOSED issues riding along so the
    mirror marks them closed on any sync, not just a complete one (#86). `complete` describes only the
    open list: when it hit the limit an open issue missing from it may simply not have been fetched, and
    must not be treated as closed."""
    rc, out, err = gh.run(["issue", "list", "-R", repo, "--state", "open", "--limit", str(limit), "--json", FIELDS])
    if rc != 0:
        raise RuntimeError(f"gh issue list failed: {err.strip() or out.strip()}")
    try:
        raw = json.loads(out)
    except ValueError:
        raise RuntimeError("gh issue list returned something that is not JSON")
    rc, who, _ = gh.run(["api", "user", "--jq", ".login"])
    viewer = who.strip() if rc == 0 and who.strip() else None
    issues = [_flat(i) for i in raw]
    rc, out, err = gh.run(["issue", "list", "-R", repo, "--state", "closed", "--limit", str(closed_limit),
                           "--search", "sort:updated-desc", "--json", FIELDS])
    if rc == 0:
        try:
            issues += [_flat(i) for i in json.loads(out)]
        except ValueError:
            pass
    else:
        print(f"partyline: recently-closed issues not fetched ({err.strip() or out.strip()}); "
              "closures still rely on a complete sync", file=sys.stderr)
    return {"issues": issues, "viewer": viewer, "complete": len(raw) < limit}


def resolve_operator(flag: str | None, viewer: str | None) -> str | None:
    """Whose assignments are ordinary work (not a claim): --operator, PARTYLINE_OPERATOR, config `operator`, and
    only then the gh login. Setting it once per machine keeps every seat's sync equivalent."""
    import os

    from . import cli

    return flag or os.getenv("PARTYLINE_OPERATOR") or cli._load_config().get("operator") or viewer


def command(args):
    from . import cli

    scope, act = args.cmd, args.action
    if scope == "queue" and act == "list":
        q = {k: v for k, v in (("repo", args.repo), ("state", args.state)) if v}
        return _out(cli._request("GET", args.url, "/api/queue?" + urllib.parse.urlencode(q)))
    if scope == "queue" and act == "audit":
        q = {"repo": args.repo} if args.repo else {}
        return _out(cli._request("GET", args.url, "/api/queue/audit?" + urllib.parse.urlencode(q)))
    if scope == "queue" and act == "purge":
        return _out(cli._request("DELETE", args.url, "/api/queue?" + urllib.parse.urlencode({"repo": args.repo})))
    agent = _agent(args)
    if scope == "queue" and act == "sync":
        from . import ghclaim

        try:
            got = fetch_issues(ghclaim.Gh(), args.repo)
        except RuntimeError as exc:
            raise SystemExit(f"partyline: {exc}")
        body = {"agent_id": agent, "repo": args.repo, "viewer": resolve_operator(args.operator, got["viewer"]),
                "issues": got["issues"], "complete": got["complete"] and not args.partial,
                "change_operator": args.change_operator, "force_close": args.confirm_close}
        res = cli._request("POST", args.url, "/api/queue/sync", body)
        if res.get("closure_skipped"):
            print("partyline: " + res["closure_skipped"], file=sys.stderr)
        if not got["complete"]:
            print(f"partyline: fetched {len(got['issues'])} issues (the limit); closure is not inferred", file=sys.stderr)
        return _out(res)
    if scope == "work" and act == "next":
        from . import ghclaim

        gh = ghclaim.Gh()
        for _ in range(NEXT_VERIFY_ROUNDS):
            item = cli._request("POST", args.url, "/api/queue/next",
                                {"agent_id": agent, "queue": args.queue, "branch": args.branch,
                                 "sprint": None if args.any_scope else args.sprint})
            # A fresh claim is verified against GitHub before it is accepted: the mirror's gh_state can lag
            # by however long since the last complete sync (#86). A stale member is released with the
            # verified verdict (which marks the mirror closed) instead of drifting back into `ready`.
            # A resumed pull is the seat's own live work — never re-adjudicated here.
            if item.get("resumed"):
                break
            closed = _closed_upstream(gh, item)
            if not closed:
                break
            print(f"partyline: {', '.join(closed)} closed upstream; marking closed and pulling again",
                  file=sys.stderr)
            for m in item.get("members") or [{"source_ref": item["source_ref"]}]:
                body = {"agent_id": agent, "issue_ref": m["source_ref"]}
                if m["source_ref"] in closed:
                    body["gh_state"] = "closed"
                cli._request("POST", args.url, "/api/queue/release", body)
        else:
            raise SystemExit(f"partyline: {NEXT_VERIFY_ROUNDS} pulls in a row hit mirror-stale closed "
                             "issues; run `partyline queue sync` on the repo to refresh the mirror")
        _out(item)
        if args.github or _gh_env():
            from . import cli as _cli, ghclaim
            from pathlib import Path

            # every member of a cluster carries the claim marks, so any one of them shows who holds the work
            for m in item.get("members") or [item]:
                _cli._gh_report(ghclaim.project_claim(ghclaim.Gh(), "issue:" + m["source_ref"], agent,
                                                      Path.cwd().name.lower(), args.branch))
        return
    if scope == "work" and act == "release":
        body = {"agent_id": agent, "issue_ref": args.issue}
        if args.closed_upstream:
            body["gh_state"] = "closed"
        if args.keep_status:
            body["keep_status"] = True
        res = cli._request("POST", args.url, "/api/queue/release", body)
        _out(res)
        if args.github or _gh_env():
            from . import cli as _cli, ghclaim

            _cli._gh_report(ghclaim.release_claim(ghclaim.Gh(), "issue:" + args.issue, agent, args.note))


def _closed_upstream(gh, item: dict) -> list[str]:
    """Members of a handed-out unit that GitHub already shows CLOSED — the freshest truth, checked because
    the mirror's gh_state may lag by days (#86). A lookup that fails (no access, gh error) means 'cannot
    tell' and never blocks the pull."""
    closed = []
    for m in item.get("members") or [{"source_ref": item["source_ref"]}]:
        repo, _, num = m["source_ref"].rpartition("#")
        rc, out, _err = gh.run(["issue", "view", num, "-R", repo, "--json", "state", "--jq", ".state"])
        if rc == 0 and out.strip().upper() == "CLOSED":
            closed.append(m["source_ref"])
    return closed


def _gh_env() -> bool:
    import os

    return os.getenv("PARTYLINE_GH_CLAIM", "").lower() in ("1", "true", "yes")


def add_parser(sub):
    q = sub.add_parser("queue", help="The work queue: a mirror of GitHub issues, in the order they should be worked")
    qa = q.add_subparsers(dest="action", required=True)
    p = qa.add_parser("sync", help="Push this repo's open issues (read with your gh login) into the queue")
    p.add_argument("--repo", required=True, help="owner/repo")
    p.add_argument("--partial", action="store_true", help="Never infer that a missing issue was closed")
    p.add_argument("--operator", help="GitHub login whose assignments are ordinary work, not a claim "
                   "(default: PARTYLINE_OPERATOR, config `operator`, else your gh login)")
    p.add_argument("--change-operator", action="store_true", help="Accept a different operator than the repo's last sync")
    p.add_argument("--confirm-close", action="store_true",
                   help="Apply a closure that looks like a partial view (most open entries missing)")
    p.add_argument("--agent-id")
    p = qa.add_parser("list", help="List queue entries in order")
    p.add_argument("--repo", help="owner/repo or just repo")
    p.add_argument("--state", help="ready|untriaged|claimed|external|closed")
    p = qa.add_parser("audit", help="Untriaged intake, external claims, stale labels, work closed while held")
    p.add_argument("--repo")
    p = qa.add_parser("purge", help="Delete a test repo's entries (zz/... only)")
    p.add_argument("--repo", required=True)
    for p in qa.choices.values():
        p.set_defaults(func=command)

    w = sub.add_parser("work", help="Pull and release work from the queue")
    wa = w.add_subparsers(dest="action", required=True)
    p = wa.add_parser("next", help="Claim the next ready item on the sprint board (or resume your own)")
    p.add_argument("--queue", help="A repo (Aura or covasant/Aura). Default: the repo you registered with")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--sprint", nargs="?", const=0, default=0, type=int, metavar="N",
                   help="Pull sprint N's board, then other live sprints (backlog), then P0/P1 "
                        "anywhere in scope (default: the current sprint)")
    g.add_argument("--all", dest="any_scope", action="store_true",
                   help="Ignore the sprint board; pull the best ready item anywhere in the queue")
    p.add_argument("--branch")
    p.add_argument("--github", action="store_true", help="Also leave the claim comment and label in GitHub")
    p.add_argument("--agent-id")
    p = wa.add_parser("release", help="Give an issue back to the queue")
    p.add_argument("--issue", required=True, help="owner/repo#N")
    p.add_argument("--closed-upstream", action="store_true",
                   help="You verified the issue is CLOSED on GitHub; mark the mirror closed so it stays out")
    p.add_argument("--note")
    p.add_argument("--github", action="store_true")
    p.add_argument("--keep-status", action="store_true",
                   help="Do not auto-mark the agent available when this was the last active work claim")
    p.add_argument("--agent-id")
    for p in wa.choices.values():
        p.set_defaults(func=command)
