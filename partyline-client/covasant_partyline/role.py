"""Roles on the line: who may decide, and who may manage that (#142); stdlib only."""
import hashlib
import json
import os
import pathlib
import secrets
import subprocess

from .question import _agent, _decision_headers


def _config_path(agent):
    """This clone's config file, after checking a key would land on the right seat and stay out of git."""
    here = pathlib.Path.cwd()
    path = next((p for d in (here, *here.parents) if (p := d / ".partyline" / "config.json").is_file()), None)
    if not path:
        raise SystemExit("partyline: no .partyline/config.json here to keep the key in; run partyline init first")
    config = json.loads(path.read_text(encoding="utf-8"))
    seat = config.get("agentId") or config.get("agent_id")
    if seat != agent:
        raise SystemExit(f"partyline: {path} belongs to {seat}, not {agent}")
    ignored = subprocess.run(["git", "check-ignore", "-q", str(path)], cwd=path.parent, capture_output=True)
    if ignored.returncode == 1:
        raise SystemExit(f"partyline: {path} is not ignored by git, so the key could be committed; ignore it first")
    return path


def _save_key(path, key):
    config = {**json.loads(path.read_text(encoding="utf-8")), "decisionKey": key}
    new = path.with_name(path.name + ".new")
    new.touch(mode=0o600)
    new.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    os.replace(new, path)


def command(args):
    from . import cli

    act = args.action
    if act == "list":
        return cli._print(cli._request("GET", args.url, "/api/roles"))
    if act == "log":
        return cli._print(cli._request("GET", args.url, f"/api/roles/log?limit={args.limit}"))
    agent = _agent(args)
    proof = None if getattr(args, "request", False) else _decision_headers(agent)
    if act in ("approve", "deny"):
        return cli._print(cli._request("POST", args.url, f"/api/roles/requests/{args.id}/decide",
                                       {"agent_id": agent, "approve": act == "approve"}, proof))
    seat = agent if act == "new-key" else args.seat or agent
    body = {"agent_id": agent, "action": {"new-key": "set_key", "reset-passkeys": "reset_passkeys",
                                          "link-github": "link_github", "unlink-github": "unlink_github"}.get(act, act),
            "seat": seat, "role": getattr(args, "role", None), "reason": args.reason}
    if act in ("link-github", "unlink-github"):
        body["github_login"] = args.login
    config = cli._load_config()
    is_agents_own = seat == agent == (config.get("agentId") or config.get("agent_id"))
    key = path = None
    if act == "new-key" or act == "grant" and is_agents_own:
        kept = config.get("decisionKey") if act == "grant" else None  # asking again must not orphan the first key
        path, key = _config_path(agent), kept or "pldk_" + secrets.token_urlsafe(32)
        body["key_hash"] = hashlib.sha256(key.encode()).hexdigest()  # the key itself never leaves this machine
    res = cli._request("POST", args.url, "/api/roles/changes", body, proof)
    if key:
        _save_key(path, key)
    cli._print(res)
    if isinstance(res, dict) and res.get("state") == "open":
        print(f"Request {res.get('id')} waits for an admin; nothing has changed yet.")


def add_parser(sub):
    parser = sub.add_parser("role", help="Decision makers and admins: list, grant, revoke, approve")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list", help="Who has which role, and requests that wait for an admin")
    p = actions.add_parser("log", help="Changes and refused requests, newest first")
    p.add_argument("--limit", type=int, default=50)
    for verb, text in (("grant", "Give a seat a role"), ("revoke", "Take a role away")):
        p = actions.add_parser(verb, help=f"{text}; without an admin's proof this only asks an admin")
        p.add_argument("role", choices=("decision_maker", "admin"))
        p.add_argument("seat", nargs="?", help="Agent id or person; omit it for yourself")
    actions.add_parser("new-key", help="Replace this seat's own key; the new one is saved in this clone's config")
    p = actions.add_parser("reset-passkeys", help="Forget a person's passkeys, for a lost device")
    p.add_argument("seat")
    for verb, text in (("link-github", "Say whose GitHub login this is, so they see questions about issues assigned to them"),
                       ("unlink-github", "Undo that")):
        p = actions.add_parser(verb, help=text)
        p.add_argument("login")
        p.add_argument("seat", help="The person, by sign-in email")
    for verb in ("grant", "revoke", "new-key", "reset-passkeys", "link-github", "unlink-github"):
        actions.choices[verb].add_argument("--reason", help="Why; the admin and the log show it")
        actions.choices[verb].add_argument("--request", action="store_true", help="Ask an admin even though you have a key")
    for verb in ("approve", "deny"):
        actions.add_parser(verb, help=f"{verb.capitalize()} a request; admins only").add_argument("id", type=int)
    for p in actions.choices.values():
        p.add_argument("--agent-id")
        p.set_defaults(func=command)
