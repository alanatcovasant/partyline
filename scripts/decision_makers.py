"""The database owner's way in to roles on the line (#140, #142): make the first admin, or recover.

Everything else is done by an admin on the dashboard's Roles page or with `partyline role`.

    python scripts/decision_makers.py list
    python scripts/decision_makers.py grant ann@example.com --role admin
    python scripts/decision_makers.py grant human_alan                      # prints the key once, for the dashboard
    python scripts/decision_makers.py grant alan_orch_1 --clone ~/code/orch # saves it in that clone, never prints it
    python scripts/decision_makers.py revoke alan_orch_1
    python scripts/decision_makers.py reset-passkeys ann@example.com        # lost device, or a passkey they do not know

Granting again replaces the key. Uses the Databricks profile in --profile, or PARTYLINE_PG_CONNINFO for a local
database. A key printed inside an agent session can be read by that agent, so run `grant` in your own terminal.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys

import psycopg
from psycopg.rows import dict_row

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import migrate_schema  # noqa: E402  (also puts the app package on sys.path)
from app import deciders, passkeys  # noqa: E402


def connect():
    conninfo, kwargs, _ = migrate_schema._resolve()
    conn = psycopg.connect(conninfo, connect_timeout=15, row_factory=dict_row, **kwargs)
    conn.execute(f"SET search_path TO {migrate_schema.SCHEMA}, public")
    conn.commit()
    return conn


def clone_config(clone: str, agent_id: str) -> pathlib.Path:
    """The clone's config file, after checking the key would land on the right seat and stay out of git."""
    path = pathlib.Path(clone).expanduser() / ".partyline" / "config.json"
    if not path.is_file():
        raise SystemExit(f"{path} does not exist; run `partyline init` in that clone first")
    config = json.loads(path.read_text(encoding="utf-8"))
    seat = config.get("agentId") or config.get("agent_id")
    if seat != agent_id:
        raise SystemExit(f"{path} belongs to {seat}, not {agent_id}")
    ignored = subprocess.run(["git", "check-ignore", "-q", str(path)], cwd=path.parent, capture_output=True)
    if ignored.returncode == 1:
        raise SystemExit(f"{path} is not ignored by git, so the key could be committed; ignore it first")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description="Manage who can answer questions that need a decision")
    parser.add_argument("--profile", default=os.environ.get("DATABRICKS_CONFIG_PROFILE", "dev-eastus2"))
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    p = actions.add_parser("grant")
    p.add_argument("agent_id")
    p.add_argument("--role", choices=("decision_maker", "admin"), default="decision_maker")
    p.add_argument("--clone", help="Save the key in this clone's .partyline/config.json instead of printing it")
    actions.add_parser("revoke").add_argument("agent_id")
    actions.add_parser("reset-passkeys").add_argument("agent_id")
    args = parser.parse_args()
    os.environ["DATABRICKS_CONFIG_PROFILE"] = args.profile
    path = clone_config(args.clone, args.agent_id) if args.action == "grant" and args.clone else None

    with connect() as conn:
        if args.action == "list":
            for r in conn.execute("SELECT * FROM decision_makers ORDER BY agent_id").fetchall():
                print(f"{r['agent_id']}  {'decision maker ' * r['can_decide']}{'admin ' * r['is_admin']} granted {r['granted_at']:%Y-%m-%d %H:%M} by {r['granted_by']}")
        elif args.action == "reset-passkeys":
            n = passkeys.drop(conn, args.agent_id, passkeys=True)
            print(f"forgot {n} passkeys of {args.agent_id}; their next answer sets up a new one")
        elif args.action == "revoke":
            if not deciders.revoke(conn, args.agent_id):
                raise SystemExit(f"{args.agent_id} has no role")
            print(f"{args.agent_id} has no role any more")
        else:
            try:
                key = deciders.grant(conn, args.agent_id, args.role)
            except LookupError as exc:
                raise SystemExit(str(exc))
            what = args.role.replace("_", " ")
            if path:
                config = {**json.loads(path.read_text(encoding="utf-8")), "decisionKey": key}
                path.chmod(0o600)
                path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
                print(f"{args.agent_id} is now {what}; its key is in {path}")
            else:
                print(f"{args.agent_id} is now {what}. A person needs no key: they confirm with a passkey.\nKey for an agent, shown only now:\n{key}")


if __name__ == "__main__":
    main()
