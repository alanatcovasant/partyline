"""Post-deploy check: admins manage roles through the API, the CLI and MCP with the same rules (#142).

    python scripts/validate_admin_roles.py [profile] [app-url]

Requirements: as validate_decision_makers.py, plus the `mcp` package. The database owner's login makes one temporary
admin; everything after that goes through the app.

Positive, through each of API, CLI and MCP: the admin grants and revokes a role. A request that an agent files with
the CLI takes effect when approved, and the key the CLI made then answers a decision.
Negative, through each: the shared login without proof changes nothing. Also refused: a decision maker who is not an
admin, a wrong key, approving without proof, a key for another seat, and removing the last admin (only tested when no
real admin exists; tests/test_roles.py always covers it).
Real admins are briefly notified of the test requests; those messages are deleted again. Prints PASS/FAIL per case,
exits non-zero on any failure, and removes its roles, requests, messages and questions; its `zz_` seats stay registered.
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
    sys.exit("a local app needs PARTYLINE_PG_CONNINFO, or the role would be granted in the deployed database")
REPO = "zz/roles-validate"
CHIEF, BOSS, AGENT = SEATS = ["zz_role_chief", "zz_role_boss", "zz_role_agent"]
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
    req = urllib.request.Request(URL + path, method=method, data=json.dumps(body).encode() if body is not None else None)
    for name, value in (("Content-Type", "application/json"), ("X-Partyline-Decision-Key", key),
                        ("Authorization", TOKEN and f"Bearer {TOKEN}")):
        if value:
            req.add_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or "null")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


s, r = call("GET", "/api/roles")
check("the role routes are deployed", s == 200 and "holders" in r, f"{s} {str(r)[:200]}")
if failed:
    print("\nRESULT: FAIL")
    sys.exit(1)

import decision_makers  # noqa: E402  (after the route check, so an old deployment fails without touching the database)
from app import deciders  # noqa: E402


def change(action, seat, role, by, key=None, **more):
    return call("POST", "/api/roles/changes", {"agent_id": by, "action": action, "seat": seat, "role": role, **more}, key)


def cli(clone, *argv, key=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PARTYLINE_")}
    env |= {"PYTHONPATH": str(ROOT / "partyline-client"), **({"PARTYLINE_TOKEN": TOKEN} if TOKEN else {}),
            **({"PARTYLINE_DECISION_KEY": key} if key else {})}
    done = subprocess.run([sys.executable, "-m", "covasant_partyline.cli", "--url", URL, *argv], cwd=clone, env=env,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    return done.returncode, done.stdout + done.stderr


async def _mcp(key, **arguments):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    headers = {**({"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}), **({"X-Partyline-Decision-Key": key} if key else {})}
    async with streamablehttp_client(URL + "/mcp", headers=headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool("change_role", arguments)
            return json.loads(result.content[0].text)


def mcp(key=None, **arguments):
    try:
        return asyncio.run(asyncio.wait_for(_mcp(key, **arguments), 40))
    except Exception as exc:  # reported as a failed case, not a crash that would skip the cleanup
        return {"error": f"{type(exc).__name__}: {exc}"}


def roles_of(seat):
    return next((h["roles"] for h in call("GET", "/api/roles")[1]["holders"] if h["agent_id"] == seat), [])


purge = "/api/questions?" + urllib.parse.urlencode({"repo": REPO})
conn = decision_makers.connect()
conn.autocommit = True


def clean():
    for seat in SEATS:
        deciders.revoke(conn, seat)
    conn.execute("DELETE FROM role_changes WHERE seat = ANY(%s) OR requested_by = ANY(%s)", (SEATS, SEATS))
    call("DELETE", purge)
    conn.execute("DELETE FROM messages WHERE agent_id = ANY(%s) AND summary LIKE 'Role request %%'", (SEATS,))


try:
    for seat in SEATS:
        s, r = call("POST", "/api/agents", {"agent_id": seat, "owner": "validate", "repo": REPO})
        check(f"fixture: register {seat}", s == 200, f"{s} {r}")
    clean()
    chief, boss = deciders.grant(conn, CHIEF, "admin"), deciders.grant(conn, BOSS)

    with tempfile.TemporaryDirectory() as clone:
        subprocess.run(["git", "init", "-q", clone], check=True)
        pathlib.Path(clone, ".gitignore").write_text(".partyline/\n")
        config = pathlib.Path(clone, ".partyline", "config.json")
        config.parent.mkdir()
        config.write_text(json.dumps({"agentId": AGENT, "url": URL}))
        as_chief = ("--agent-id", CHIEF)

        s, r = change("grant", AGENT, "decision_maker", CHIEF, chief)
        check("POS: API: an admin grants a role", s == 200 and roles_of(AGENT) == ["decision_maker"], f"{s} {r}")
        s, r = change("revoke", AGENT, "decision_maker", CHIEF, chief)
        check("POS: API: and revokes it", s == 200 and roles_of(AGENT) == [], f"{s} {r}")
        rc, out = cli(clone, "role", "grant", "decision_maker", AGENT, *as_chief, key=chief)
        check("POS: CLI: an admin grants a role", rc == 0 and roles_of(AGENT) == ["decision_maker"], out[-300:])
        rc, out = cli(clone, "role", "revoke", "decision_maker", AGENT, *as_chief, key=chief)
        check("POS: CLI: and revokes it", rc == 0 and roles_of(AGENT) == [], out[-300:])
        r = mcp(chief, agent_id=CHIEF, action="grant", seat=AGENT, role="decision_maker")
        check("POS: MCP: an admin grants a role", r.get("state") == "approved" and roles_of(AGENT) == ["decision_maker"], str(r))
        r = mcp(chief, agent_id=CHIEF, action="revoke", seat=AGENT, role="decision_maker")
        check("POS: MCP: and revokes it", r.get("state") == "approved" and roles_of(AGENT) == [], str(r))

        s, r = change("grant", AGENT, "admin", CHIEF)
        check("NEG: API: without proof it is only a request", s == 200 and r["state"] == "open" and roles_of(AGENT) == [], f"{s} {r}")
        s, denied = call("POST", f"/api/roles/requests/{r['id']}/decide", {"agent_id": CHIEF, "approve": True})
        check("NEG: and approving it needs proof", s == 403, f"{s} {denied}")
        r = mcp(agent_id=CHIEF, action="grant", seat=AGENT, role="admin")
        check("NEG: MCP: without proof it is only a request", r.get("state") == "open" and roles_of(AGENT) == [], str(r))
        s, r = change("grant", AGENT, "admin", BOSS, boss)
        check("NEG: a decision maker who is not an admin is refused", s == 403, f"{s} {r}")
        s, r = change("grant", AGENT, "admin", CHIEF, "pldk_wrong")
        check("NEG: a wrong key is refused", s == 403, f"{s} {r}")
        s, r = change("grant", AGENT, "admin", BOSS, None, key_hash="0" * 64)
        check("NEG: a key for another seat is refused", s == 403, f"{s} {r}")
        if call("GET", "/api/roles")[1] and deciders.admins(conn) == [CHIEF]:
            s, r = change("revoke", CHIEF, "admin", CHIEF, chief)
            check("NEG: the last admin cannot be removed", s == 409, f"{s} {r}")

        rc, out = cli(clone, "role", "grant", "decision_maker", "--reason", "validator")
        key = json.loads(config.read_text()).get("decisionKey", "")
        check("NEG: CLI: an agent's own request changes nothing yet", rc == 0 and "waits for an admin" in out and roles_of(AGENT) == [], out[-300:])
        check("NEG: and its key is saved but never shown", key.startswith("pldk_") and key not in out)
        waiting = [x for x in call("GET", "/api/roles")[1]["requests"] if x["requested_by"] == AGENT]
        rc, out = cli(clone, "role", "approve", str(waiting[0]["id"]) if waiting else "0", *as_chief, key=chief)
        check("POS: CLI: an admin approves it", rc == 0 and roles_of(AGENT) == ["decision_maker"], out[-300:])
        s, asked = call("POST", "/api/questions", {
            "agent_id": BOSS, "question": "validator: ship it?", "options": ["Yes", "No"], "detail": "Only a test",
            "recommendation": "Yes", "justification": "A test", "recipient": AGENT, "repo": REPO, "needs_decision": True})
        rc, out = cli(clone, "question", "answer", str(asked.get("id")), "--choose", "1")
        check("POS: and the key it made answers a decision", rc == 0 and '"answered"' in out, f"{asked} {out[-300:]}")
        text = json.dumps([call("GET", "/api/roles")[1], call("GET", "/api/roles/log")[1]])
        check("NEG: no key or hash is listed or logged", "key_hash" not in text and "pldk_" not in text)
finally:
    clean()
    left = [seat for seat in SEATS if roles_of(seat)]
    check("cleanup: no test role is left", not left, str(left))
    conn.close()
    print("\nRESULT: " + ("PASS" if not failed else f"FAIL ({failed})"))
sys.exit(1 if failed else 0)
