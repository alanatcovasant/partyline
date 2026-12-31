"""Post-deploy check: personal settings & private contact details (#144).

    python scripts/validate_profile.py [profile] [app-url]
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
REPO = "zz/profile-validate"
ALICE, BOB = SEATS = ["zz_prof_alice", "zz_prof_bob"]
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


def cli(clone, *argv):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PARTYLINE_")}
    env |= {"PYTHONPATH": str(ROOT / "partyline-client"), **({"PARTYLINE_TOKEN": TOKEN} if TOKEN else {})}
    done = subprocess.run([sys.executable, "-m", "covasant_partyline.cli", "--url", URL, *argv],
                          cwd=clone, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    return done.returncode, done.stdout + done.stderr


async def _mcp(tool, **arguments):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    headers = {"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}
    async with streamablehttp_client(URL + "/mcp", headers=headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(tool, arguments)
            return json.loads(result.content[0].text)


def mcp(tool, **arguments):
    try:
        return asyncio.run(asyncio.wait_for(_mcp(tool, **arguments), 40))
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


s, r = call("GET", f"/api/profiles/{ALICE}?agent_id={ALICE}")
check("profile route is deployed", s == 200 and r.get("theme") == "system", f"{s} {str(r)[:200]}")
if failed:
    print("\nRESULT: FAIL")
    sys.exit(1)

import decision_makers  # noqa: E402

conn = decision_makers.connect()
conn.autocommit = True

try:
    for aid in SEATS:
        s, _ = call("POST", "/api/agents", {"agent_id": aid, "owner": "zz_owner", "repo": REPO})
        check(f"register {aid}", s == 200)

    s, r = call("PUT", f"/api/profiles/{ALICE}", {"agent_id": ALICE, "theme": "dark", "email": "zz_alice@example.com"})
    check("save profile via API", s == 200 and r.get("theme") == "dark" and r.get("email") == "zz_alice@example.com", f"{s} {r}")

    # Negative: other seat cannot read or edit
    s, _ = call("GET", f"/api/profiles/{ALICE}?agent_id={BOB}")
    check("other seat cannot read profile", s == 403, str(s))
    s, _ = call("PUT", f"/api/profiles/{ALICE}", {"agent_id": BOB, "theme": "light"})
    check("other seat cannot edit profile", s == 403, str(s))

    # Negative: invalid email refused
    s, _ = call("PUT", f"/api/profiles/{ALICE}", {"agent_id": ALICE, "email": "bad-email"})
    check("invalid email refused", s == 422, str(s))

    # Absent from agent list
    s, agents = call("GET", "/api/agents?include_stale=true")
    check("contact email absent from agent list", s == 200 and "zz_alice@example.com" not in json.dumps(agents))

    # CLI round-trip
    with tempfile.TemporaryDirectory() as clone:
        rc, out = cli(clone, "profile", "set", "--agent-id", ALICE, "--theme", "light")
        check("save theme via CLI", rc == 0, out[:200])

    # MCP round-trip
    res = mcp("get_profile", agent_id=ALICE)
    check("read profile via MCP", res.get("theme") == "light", str(res))

    # Delete
    s, r = call("DELETE", f"/api/profiles/{ALICE}?agent_id={ALICE}")
    check("delete profile", s == 200 and r.get("deleted") is True, f"{s} {r}")
finally:
    conn.execute("DELETE FROM user_profiles WHERE agent_id = ANY(%s)", (SEATS,))
    conn.execute("DELETE FROM agents WHERE agent_id = ANY(%s)", (SEATS,))
    conn.close()

print("\nRESULT: " + ("PASS" if not failed else f"FAIL ({failed})"))
sys.exit(1 if failed else 0)
