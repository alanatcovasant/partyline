"""Event subscription & dependency notification CLI commands (#20); stdlib only."""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.parse
from typing import Any

_ISSUE_REF_RE = re.compile(r"^(?:issue:)?([^/\s]+/[^#\s]+)#(\d+)$", re.IGNORECASE)


def _agent(args: argparse.Namespace) -> str:
    from . import cli

    agent = getattr(args, "agent_id", None) or cli.resolve_agent_id()
    if not agent:
        raise SystemExit("partyline: no agent identity; run `partyline init` or pass --agent-id")
    return agent


def _parse_kv(items: list[str] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for raw in items or []:
        if "=" not in raw:
            sys.exit(f"partyline: expected KEY=VALUE, got {raw!r}")
        k, v = raw.split("=", 1)
        k = k.strip()
        v_s = v.strip()
        if not k:
            sys.exit(f"partyline: empty key in {raw!r}")
        if v_s.lower() == "true":
            out[k] = True
        elif v_s.lower() == "false":
            out[k] = False
        elif v_s.isdigit():
            out[k] = int(v_s)
        else:
            out[k] = v_s
    return out


def _parse_int_csv(raw: str | None) -> list[int]:
    if not raw:
        return []
    out: list[int] = []
    for part in raw.split(","):
        p = part.strip().lstrip("#")
        if not p:
            continue
        if not p.isdigit():
            sys.exit(f"partyline: expected integer in comma list, got {part!r}")
        out.append(int(p))
    return out


def parse_issue_ref(ref: str) -> tuple[str | None, int | None]:
    m = _ISSUE_REF_RE.match(ref.strip())
    if m:
        return m.group(1), int(m.group(2))
    s = ref.strip().lstrip("#")
    if s.isdigit():
        return None, int(s)
    return None, None


def _out(data: Any) -> None:
    print(json.dumps(data, indent=2, default=str))


def cmd_subscribe(args: argparse.Namespace) -> None:
    from . import cli

    agent = _agent(args)
    filt = _parse_kv(args.filter)
    ev_type = args.event_type.strip().lower()
    if args.target:
        filt["target"] = cli.normalize_target(args.target) if ev_type.startswith("claim.") else args.target
    if args.repo:
        filt["repo"] = args.repo
    if args.issue:
        parsed_repo, parsed_num = parse_issue_ref(args.issue)
        if parsed_repo and "repo" not in filt:
            filt["repo"] = parsed_repo
        filt["issue"] = parsed_num if parsed_num is not None else args.issue
    if args.pr is not None:
        filt["pr"] = args.pr
    if args.sha:
        filt["commit_sha"] = args.sha
    if args.build:
        filt["build_stamp"] = args.build

    body = {
        "agent_id": agent,
        "event_type": ev_type,
        "filter": filt,
        "once": not args.recurring,
        "notify_self": args.notify_self,
        "ttl_seconds": args.ttl,
        "note": args.note,
        "check_satisfied": not args.no_check_satisfied,
    }
    _out(cli._request("POST", args.url, "/api/subscriptions", body))


def cmd_subscriptions(args: argparse.Namespace) -> None:
    from . import cli

    params: dict[str, str] = {"limit": str(args.limit)}
    if args.status:
        params["status"] = args.status
    if args.event_type:
        params["event_type"] = args.event_type
    if not args.all:
        agent = args.agent_id or cli.resolve_agent_id()
        if agent:
            params["agent_id"] = agent
    q = "?" + urllib.parse.urlencode(params)
    _out(cli._request("GET", args.url, f"/api/subscriptions{q}"))


def cmd_unsubscribe(args: argparse.Namespace) -> None:
    from . import cli

    params: dict[str, str] = {}
    agent = args.agent_id or cli.resolve_agent_id()
    if agent:
        params["agent_id"] = agent
    if args.force:
        params["force"] = "true"
    q = ("?" + urllib.parse.urlencode(params)) if params else ""
    _out(cli._request("DELETE", args.url, f"/api/subscriptions/{urllib.parse.quote(args.subscription_id)}{q}"))


def cmd_emit(args: argparse.Namespace) -> None:
    from . import cli

    attrs = _parse_kv(args.attr)
    issues = _parse_int_csv(args.issues)
    if args.issue is not None:
        attrs["issue_number"] = args.issue
        if args.issue not in issues:
            issues.append(args.issue)
    if issues:
        attrs["issues"] = issues

    prs = _parse_int_csv(args.prs)
    if args.pr is not None:
        attrs["pr_number"] = args.pr
        if args.pr not in prs:
            prs.append(args.pr)
    if prs:
        attrs["prs"] = prs

    if args.sha:
        attrs["commit_sha"] = args.sha
    if args.build:
        attrs["build_stamp"] = args.build
    if args.agent_id:
        attrs["actor_agent_id"] = args.agent_id

    body = {
        "event_type": args.event_type.strip().lower(),
        "source": args.source,
        "repo": args.repo,
        "target": args.target,
        "attributes": attrs,
        "idempotency_key": args.idempotency_key,
    }
    _out(cli._request("POST", args.url, "/api/events", body))


def cmd_events(args: argparse.Namespace) -> None:
    from . import cli

    params: dict[str, str] = {"limit": str(args.limit)}
    if args.event_type:
        params["event_type"] = args.event_type
    if args.target:
        params["target"] = args.target
    if args.repo:
        params["repo"] = args.repo
    q = "?" + urllib.parse.urlencode(params)
    _out(cli._request("GET", args.url, f"/api/events{q}"))


def subscribe_claim_wait(url: str, agent_id: str, blocker: dict[str, Any], note: str | None = None) -> dict[str, Any]:
    """Subscribe `agent_id` to `claim.released` for the blocking claim's target."""
    from . import cli

    target = blocker.get("resource_path")
    holder = blocker.get("agent_id") or "another agent"
    body = {
        "agent_id": agent_id,
        "event_type": "claim.released",
        "filter": {"target": target},
        "once": True,
        "note": note or f"Waiting for claim on {target} (held by {holder})",
        "check_satisfied": True,
    }
    return cli._request("POST", url, "/api/subscriptions", body)


def subscribe_vq_deploy_watch(
    url: str, agent_id: str, issue_ref: str, target: str, note: str | None = None
) -> dict[str, Any]:
    """Subscribe `agent_id` to `deploy.completed` for a VQ target + issue."""
    from . import cli

    repo, issue_num = parse_issue_ref(issue_ref)
    filt: dict[str, Any] = {"target": target}
    if repo:
        filt["repo"] = repo
    if issue_num is not None:
        filt["issue"] = issue_num
    body = {
        "agent_id": agent_id,
        "event_type": "deploy.completed",
        "filter": filt,
        "once": True,
        "note": note or f"Validate {issue_ref} on {target} once deployed",
        "check_satisfied": True,
    }
    return cli._request("POST", url, "/api/subscriptions", body)


def add_parser(sub: argparse._SubParsersAction) -> None:
    sp = sub.add_parser(
        "subscribe",
        help="Subscribe to be notified when a domain event occurs (deploy.completed, claim.released, github.issue.closed, ...)",
    )
    sp.add_argument("event_type", help="Event type, e.g. deploy.completed, claim.released, github.issue.closed")
    sp.add_argument("--agent-id", dest="agent_id", help="Agent to notify (defaults to local .partyline/config.json)")
    sp.add_argument("--target", help="Target env (dev-eastus2) or claim target (path, issue:, src:)")
    sp.add_argument("--repo", help="Repository filter (e.g. covasant/Aura)")
    sp.add_argument("--issue", help="Issue number or owner/repo#N")
    sp.add_argument("--pr", type=int, help="PR number filter")
    sp.add_argument("--sha", help="Commit SHA filter (prefix >= 7 chars allowed)")
    sp.add_argument("--build", help="Build stamp filter")
    sp.add_argument("--filter", action="append", help="Extra KEY=VALUE filter constraint (repeatable)")
    sp.add_argument("--note", help="Reminder note echoed back in the wake notification")
    sp.add_argument("--ttl", type=int, default=86400, help="Subscription TTL in seconds (default: 86400)")
    sp.add_argument("--recurring", action="store_true", help="Keep active after firing (default: one-shot)")
    sp.add_argument("--notify-self", action="store_true", help="Notify even if this agent triggered the event")
    sp.add_argument("--no-check-satisfied", action="store_true", help="Skip immediate already_satisfied check")
    sp.set_defaults(func=cmd_subscribe)

    sp = sub.add_parser("subscriptions", help="List event subscriptions")
    sp.add_argument("--agent-id", dest="agent_id", help="Filter by agent id (default: local agent unless --all)")
    sp.add_argument("--all", action="store_true", help="List subscriptions across all agents")
    sp.add_argument("--status", default="active", choices=["active", "fired", "cancelled", "expired", "all"])
    sp.add_argument("--event-type", dest="event_type")
    sp.add_argument("--limit", type=int, default=200)
    sp.set_defaults(func=cmd_subscriptions)

    sp = sub.add_parser("unsubscribe", help="Cancel an active event subscription")
    sp.add_argument("subscription_id", help="Subscription UUID")
    sp.add_argument("--agent-id", dest="agent_id", help="Owning agent id (defaults to local identity)")
    sp.add_argument("--force", action="store_true", help="Cancel regardless of owning agent")
    sp.set_defaults(func=cmd_unsubscribe)

    sp = sub.add_parser("emit", help="Emit a domain event (e.g. from deploy.sh, CI, or GitHub Actions)")
    sp.add_argument("event_type", help="Event type, e.g. deploy.completed, github.issue.closed")
    sp.add_argument("--source", default="cli", help="Producer label (e.g. deploy.sh, github-actions)")
    sp.add_argument("--target", help="Target env or resource")
    sp.add_argument("--repo", help="Repository name (e.g. covasant/Aura)")
    sp.add_argument("--issue", type=int, help="Single GitHub issue number")
    sp.add_argument("--issues", help="Comma-separated issue numbers (e.g. 6793,6801)")
    sp.add_argument("--pr", type=int, help="Single PR number")
    sp.add_argument("--prs", help="Comma-separated PR numbers")
    sp.add_argument("--sha", help="Commit SHA")
    sp.add_argument("--build", help="Build stamp")
    sp.add_argument("--agent-id", dest="agent_id", help="Acting agent id (for self-suppression)")
    sp.add_argument("--attr", action="append", help="Extra KEY=VALUE event attribute (repeatable)")
    sp.add_argument("--idempotency-key", dest="idempotency_key", help="Deduplicate retries on this key")
    sp.set_defaults(func=cmd_emit)

    sp = sub.add_parser("events", help="Inspect recent domain events")
    sp.add_argument("--event-type", dest="event_type")
    sp.add_argument("--target")
    sp.add_argument("--repo")
    sp.add_argument("--limit", type=int, default=50)
    sp.set_defaults(func=cmd_events)
