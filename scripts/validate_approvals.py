"""Post-deploy check: scoped, expiring approvals (#147).

    python scripts/validate_approvals.py [profile] [app-url]
"""
import json
import os
import pathlib
import subprocess
import sys
import urllib.error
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
REPO = "zz/approvals-validate"
REQ, BOSS = SEATS = ["zz_appr_req", "zz_appr_boss"]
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


s, r = call("GET", "/api/approvals")
check("approvals route is deployed", s == 200 and isinstance(r, list), f"{s} {str(r)[:200]}")
if failed:
    print("\nRESULT: FAIL")
    sys.exit(1)

import decision_makers  # noqa: E402
from app import deciders  # noqa: E402

conn = decision_makers.connect()
conn.autocommit = True

try:
    for aid in SEATS:
        s, _ = call("POST", "/api/agents", {"agent_id": aid, "owner": "zz_owner", "repo": REPO})
        check(f"register {aid}", s == 200)
    boss_key = deciders.grant(conn, BOSS, "decision_maker")

    s, r = call("POST", "/api/approvals", {"agent_id": REQ, "action": "zz_deploy", "target": "zz_dev", "commit_sha": "c1"})
    check("request approval", s == 200 and r.get("state") == "open", f"{s} {r}")
    aid = r["id"]

    # Negative: unproved approve refused
    s, _ = call("POST", f"/api/approvals/{aid}/decide", {"agent_id": BOSS, "approve": True})
    check("approve without proof refused", s == 403, str(s))

    # Approve with proof
    s, r = call("POST", f"/api/approvals/{aid}/decide", {"agent_id": BOSS, "approve": True}, boss_key)
    check("approve with proof", s == 200 and r.get("state") == "approved", f"{s} {r}")

    # Negative: wrong commit
    s, _ = call("POST", "/api/approvals/check", {"action": "zz_deploy", "target": "zz_dev", "commit_sha": "other"})
    check("wrong commit refused", s == 404, str(s))

    # Positive: exact match passes once
    s, r = call("POST", "/api/approvals/check", {"action": "zz_deploy", "target": "zz_dev", "commit_sha": "c1"})
    check("exact approval passes once", s == 200 and r.get("ok") is True, f"{s} {r}")

    # Negative: second use refused
    s, _ = call("POST", "/api/approvals/check", {"action": "zz_deploy", "target": "zz_dev", "commit_sha": "c1"})
    check("second use refused", s == 409, str(s))
finally:
    conn.execute("DELETE FROM approvals WHERE requester = ANY(%s)", (SEATS,))
    conn.execute("DELETE FROM decision_makers WHERE agent_id = ANY(%s)", (SEATS,))
    conn.execute("DELETE FROM messages WHERE agent_id = ANY(%s)", (SEATS,))
    conn.execute("DELETE FROM agents WHERE agent_id = ANY(%s)", (SEATS,))
    conn.close()

print("\nRESULT: " + ("PASS" if not failed else f"FAIL ({failed})"))
sys.exit(1 if failed else 0)
