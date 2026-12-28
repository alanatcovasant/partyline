"""Post-deploy validator: opening the dashboard registers a person, and an email may be typed with capitals (#157).

    python scripts/validate_person_registration.py [profile] [app-url]

Requirements: as validate_decision_makers.py. The database owner's login makes one temporary admin; everything after that
goes through the app. Takes a few seconds.

Positive: the caller's own sign-in is registered; a role is given to and taken from a person whose email is typed with capitals.
Negative: an email nobody has signed in with, and an agent id typed with capitals, are refused.
A FIRST sign-in cannot be produced here, because this script only has the login of somebody who is registered already;
tests/test_people.py covers it.
Prints PASS/FAIL per case, exits non-zero on any failure, and removes its roles and log entries; its `zz_` seats stay registered.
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
    sys.exit("a local app needs PARTYLINE_PG_CONNINFO, or the role would be granted in the deployed database")
CHIEF, PERSON, TYPED, STRANGER = "zz_reg_chief", "zz_reg_person@example.invalid", "zz_Reg_Person@Example.invalid", "zz_reg_nobody@example.invalid"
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


s, me = call("GET", "/api/people/me")
check("the person routes are deployed", s == 200 and "person" in me, f"{s} {str(me)[:200]}")
if failed:
    print("\nRESULT: FAIL")
    sys.exit(1)

import decision_makers  # noqa: E402  (after the route check, so an old deployment fails without touching the database)
from app import deciders  # noqa: E402

conn = decision_makers.connect()
conn.autocommit = True


def clean():
    conn.execute("DELETE FROM decision_makers WHERE agent_id = ANY(%s)", ([CHIEF, PERSON],))
    conn.execute("DELETE FROM role_changes WHERE requested_by = %s", (CHIEF,))


def change(action, seat):
    return call("POST", "/api/roles/changes", {"agent_id": CHIEF, "action": action, "seat": seat, "role": "decision_maker"}, key)


done = False
try:
    clean()
    if me["person"]:
        s, rows = call("GET", "/api/agents?include_stale=true")
        check("POS: whoever is signed in is registered", s == 200 and me["person"] in [a["agent_id"] for a in rows], str(s))
    else:
        print("SKIP: this host has no verified sign-in, so nobody is registered by opening it")
    for seat, repo in ((CHIEF, "zz/register-validate"), (PERSON, "dashboard")):
        s, r = call("POST", "/api/agents", {"agent_id": seat, "owner": "validate", "repo": repo})
        check(f"fixture: register {seat}", s == 200, f"{s} {r}")
    key = deciders.grant(conn, CHIEF, "admin")
    s, r = change("grant", TYPED)
    check("POS: a role goes to the person whose email is typed with capitals", s == 200 and r["seat"] == PERSON, f"{s} {r}")
    s, r = change("revoke", TYPED)
    check("POS: and is taken away the same way", s == 200 and r["seat"] == PERSON, f"{s} {r}")
    s, r = change("grant", STRANGER)
    check("NEG: an email nobody has signed in with is refused", s == 404, f"{s} {r}")
    s, r = change("grant", CHIEF.upper())
    check("NEG: an agent id with other capitals is refused", s == 404, f"{s} {r}")
    done = True
finally:
    clean()
    left = conn.execute("SELECT agent_id FROM decision_makers WHERE agent_id LIKE 'zz\\_reg%'").fetchall()
    conn.close()
    check("cleanup: no test seat has a role", not left, str(left))
    check("the run finished", done)
    print("\nRESULT: " + ("PASS" if not failed else f"FAIL ({failed})"))
sys.exit(1 if failed else 0)
