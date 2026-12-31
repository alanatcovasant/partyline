"""Post-deploy check: admins control seats through API, CLI, and MCP (#143).

    python scripts/validate_admin_seats.py [profile] [app-url]

Uses only `zz_` temporary seats and cleans up claims, questions, messages, roles, and seats.
Prints PASS/FAIL per case and exits non-zero on any failure.
"""
import asyncio
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
PROFILE = sys.argv[1] if len(sys.argv) > 1 else "dev-eastus2"
URL = (sys.argv[2] if len(sys.argv) > 2 else
       "https://mcp-covasant-partyline-7405607474919121.1.azure.databricksapps.com").rstrip("/")
os.environ["DATABRICKS_CONFIG_PROFILE"] = PROFILE
LOCAL = URL.startswith(("http://localhost", "http://127."))
if LOCAL and not os.getenv("PARTYLINE_PG_CONNINFO"):
    sys.exit("a local app needs PARTYLINE_PG_CONNINFO")
REPO = "zz/admin-seats-validate"
CHIEF, AGENT, OTHER = SEATS = ["zz_as_chief", "zz_as_agent", "zz_as_other"]
failed = 0


def check(name, ok, detail=""):
    global failed
    print(("PASS" if ok else "FAIL") + f": {name}" + (f"  [{detail}]" if detail and not ok else ""), flush=True)
    failed += not ok


def token():
    if LOCAL or os.getenv("PARTYLINE_TOKEN"):
        return os.getenv("PARTYLINE_TOKEN")
    out = subprocess.run(["databricks", "auth", "token", "-p", PROFILE], stdin=subprocess.DEVNULL,
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)["access_token"]


TOKEN = token()


def call(method, path, body=None, key=None):
    req = urllib.request.Request(
        URL + path, method=method, data=json.dumps(body).encode() if body is not None else None
    )
    for name, value in (("Content-Type", "application/json"), ("X-Partyline-Decision-Key", key),
                        ("Authorization", TOKEN and f"Bearer {TOKEN}")):
        if value:
            req.add_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or "null")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


s, r = call("GET", "/api/admin/seats?repo=" + urllib.parse.quote(REPO))
check("admin seats route is deployed", s == 200 and isinstance(r, list), f"{s} {str(r)[:200]}")
if failed:
    print("\nRESULT: FAIL")
    sys.exit(1)

import decision_makers  # noqa: E402
from app import deciders  # noqa: E402


def cli(clone, *argv, key=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PARTYLINE_")}
    env |= {"PYTHONPATH": str(ROOT / "partyline-client"), **({"PARTYLINE_TOKEN": TOKEN} if TOKEN else {}),
            **({"PARTYLINE_DECISION_KEY": key} if key else {})}
    done = subprocess.run([sys.executable, "-m", "covasant_partyline.cli", "--url", URL, *argv],
                          cwd=clone, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    return done.returncode, done.stdout + done.stderr


async def _mcp(tool, key=None, **arguments):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    headers = {**({"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}),
               **({"X-Partyline-Decision-Key": key} if key else {})}
    async with streamablehttp_client(URL + "/mcp", headers=headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(tool, arguments)
            return json.loads(result.content[0].text)


def mcp(tool, key=None, **arguments):
    try:
        return asyncio.run(asyncio.wait_for(_mcp(tool, key, **arguments), 40))
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


conn = decision_makers.connect()
conn.autocommit = True
claim_path = f"issue:{REPO}#1"

try:
    for aid in SEATS:
        s, _ = call("POST", "/api/agents", {"agent_id": aid, "owner": "zz_owner", "repo": REPO})
        check(f"register {aid}", s == 200)
    chief_key = deciders.grant(conn, CHIEF, "admin")

    # Negative: non-admin refused every mutating operation
    for method, path, body in [
        ("PATCH", f"/api/admin/seats/{AGENT}", {"agent_id": OTHER, "display_name": "Bad"}),
        ("POST", f"/api/admin/seats/{AGENT}/retire", {"agent_id": OTHER, "reason": "bad"}),
        ("POST", f"/api/admin/seats/{AGENT}/restore", {"agent_id": OTHER}),
        ("POST", f"/api/admin/seats/{AGENT}/block", {"agent_id": OTHER, "reason": "bad"}),
        ("POST", f"/api/admin/seats/{AGENT}/unblock", {"agent_id": OTHER}),
        ("POST", f"/api/admin/seats/{AGENT}/release-claim", {"agent_id": OTHER, "resource_path": claim_path}),
    ]:
        s, _ = call(method, path, body)
        check(f"non-admin refused {method} {path}", s == 403, str(s))

    # Block and verify posting is refused with reason
    s, r = call("POST", f"/api/admin/seats/{AGENT}/block", {"agent_id": CHIEF, "reason": "zz_loop"}, chief_key)
    check("admin blocks seat via API", s == 200 and r.get("blocked_reason") == "zz_loop", f"{s} {r}")
    s, r = call("POST", "/api/messages", {"agent_id": AGENT, "message_type": "status", "repo": REPO, "payload": "hi"})
    check("blocked seat cannot post", s == 403 and "zz_loop" in str(r), f"{s} {r}")

    # Unblock via CLI
    with tempfile.TemporaryDirectory() as clone:
        rc, out = cli(clone, "admin-seat", "unblock", AGENT, "--agent-id", CHIEF, "--reason", "zz_ok", key=chief_key)
        check("admin unblocks seat via CLI", rc == 0, out[:300])

    # Acquire a claim, then retire via API (releases claim)
    s, r = call("POST", "/api/claims", {"agent_id": AGENT, "repo": REPO, "resource_path": claim_path})
    check("agent acquires claim", s == 200 and r.get("acquired"), f"{s} {r}")
    s, r = call("POST", f"/api/admin/seats/{AGENT}/retire", {"agent_id": CHIEF, "reason": "zz_done"}, chief_key)
    check("admin retires seat and releases claim", s == 200 and any(c["resource_path"] == claim_path for c in r.get("released_claims", [])), f"{s} {r}")

    # Retired seat cannot be addressed
    s, r = call("POST", "/api/messages", {"agent_id": OTHER, "recipient": AGENT, "message_type": "status", "repo": REPO, "payload": "ping"})
    check("retired seat cannot be addressed", s == 403 and "zz_done" in str(r), f"{s} {r}")

    # Restore via MCP
    res = mcp("manage_seat", key=chief_key, agent_id=CHIEF, action="restore", seat=AGENT, reason="zz_back")
    check("admin restores seat via MCP", res.get("agent_id") == AGENT and res.get("retired_at") is None, str(res))

    # Release another seat's claim via API
    s, r = call("POST", "/api/claims", {"agent_id": AGENT, "repo": REPO, "resource_path": claim_path})
    check("agent re-acquires claim", s == 200 and r.get("acquired"), f"{s} {r}")
    s, r = call("POST", f"/api/admin/seats/{AGENT}/release-claim", {"agent_id": CHIEF, "resource_path": claim_path, "reason": "zz_stale"}, chief_key)
    check("admin releases another seat's claim", s == 200 and r.get("released") is True, f"{s} {r}")

    # Verify log contains seat actions
    s, log = call("GET", "/api/roles/log?limit=50")
    acts = {e.get("action") for e in (log or []) if e.get("seat") == AGENT}
    check("admin log records seat changes", {"seat_block", "seat_unblock", "seat_retire", "seat_restore", "seat_release_claim"}.issubset(acts), str(acts))
finally:
    conn.execute("DELETE FROM claims WHERE agent_id = ANY(%s)", (SEATS,))
    conn.execute("DELETE FROM role_changes WHERE seat = ANY(%s) OR requested_by = ANY(%s)", (SEATS, SEATS))
    conn.execute("DELETE FROM decision_makers WHERE agent_id = ANY(%s)", (SEATS,))
    conn.execute("DELETE FROM messages WHERE agent_id = ANY(%s) OR recipient = ANY(%s)", (SEATS, SEATS))
    conn.execute("DELETE FROM agents WHERE agent_id = ANY(%s)", (SEATS,))
    conn.close()

print("\nRESULT: " + ("PASS" if not failed else f"FAIL ({failed})"))
sys.exit(1 if failed else 0)
