"""Post-deploy check: a person's linked names share one role and one inbox (#142).

    python scripts/validate_person_names.py [profile] [app-url]

Requirements: as validate_decision_makers.py (database owner's profile; PARTYLINE_PG_CONNINFO for a local app).

Positive: a question put to a linked name waits on the person, and the person's key answers it under either name; on Databricks the caller's sign-in is known.
Negative: on a local app a forged sign-in header is ignored; before linking, the same answer is refused; an agent's id cannot be linked; a login that belongs to a
decision maker cannot link a name without the key; an unknown name is refused.
The link used here is written straight to the database for a made-up person, because the app only links names to the
login that calls it, and this must not touch the caller's own names. Linking through the app is covered by
tests/test_people.py. Prints PASS/FAIL per case, exits non-zero on any failure, and removes what it made; its
`zz_` seats stay registered.
"""
import json
import os
import pathlib
import subprocess
import sys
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
REPO, AGENT = "zz/people-validate", "zz_people_agent"
PERSON, NAME = "zz_person@example.invalid", "zz_person_name"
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


def answer(question, name, key=None):
    return call("POST", f"/api/questions/{question}/answer", {"agent_id": name, "choice": 1}, key)


s, mine = call("GET", "/api/people/me")
check("the person routes are deployed", s == 200 and "names" in mine, f"{s} {str(mine)[:200]}")
if LOCAL:
    forged = urllib.request.Request(URL + "/api/people/me", headers={"X-Forwarded-Email": "forged@example.invalid"})
    with urllib.request.urlopen(forged, timeout=30) as response:
        check("NEG: away from Databricks a sign-in header is ignored", json.loads(response.read())["person"] is None)
else:
    check("POS: on Databricks the caller's verified sign-in is known", bool(mine.get("person")), str(mine))
if failed:
    print("\nRESULT: FAIL")
    sys.exit(1)

import decision_makers  # noqa: E402  (after the route check, so an old deployment fails without touching the database)
from app import deciders  # noqa: E402

purge = "/api/questions?" + urllib.parse.urlencode({"repo": REPO})
conn = decision_makers.connect()
conn.autocommit = True
try:
    call("DELETE", purge)
    for seat, repo in ((AGENT, REPO), (NAME, "dashboard"), (PERSON, "dashboard")):
        s, r = call("POST", "/api/agents", {"agent_id": seat, "owner": "validate", "repo": repo})
        check(f"fixture: register {seat}", s == 200, f"{s} {r}")
    key = deciders.grant(conn, PERSON)

    def ask():
        s, r = call("POST", "/api/questions", {
            "agent_id": AGENT, "question": "validator: ship it?", "options": ["Yes", "No"], "detail": "Only a test",
            "recommendation": "Yes", "justification": "A test", "recipient": NAME, "mentions": [PERSON], "repo": REPO,
            "needs_decision": True})
        if s != 200:
            raise SystemExit(f"FAIL: could not ask: {s} {r}")
        return r

    first = ask()
    s, r = answer(first["id"], NAME, key)
    check("NEG: before linking, the person's key does not work under the other name", s == 403, f"{s} {r}")
    s, r = call("POST", "/api/people/me/names", {"name": AGENT})
    check("NEG: an agent's id cannot be linked to a person", s == 403, f"{s} {r}")
    s, r = call("POST", "/api/people/me/names", {"name": "zz_never_registered"})
    check("NEG: an unknown name is refused", s in (403, 404), f"{s} {r}")
    if mine["decision_maker"]:
        s, r = call("POST", "/api/people/me/names", {"name": NAME})
        check("NEG: a decision maker's login cannot link a name without the key", s == 403, f"{s} {r}")

    conn.execute("INSERT INTO person_names (name, person) VALUES (%s, %s)", (NAME, PERSON))
    second = ask()
    check("POS: a question put to the linked name waits on the person", second["waiting_on"] == PERSON, str(second))
    s, rows = call("GET", "/api/questions?" + urllib.parse.urlencode({"waiting_on": NAME, "repo": REPO, "state": "open"}))
    check("POS: and shows under either name", second["id"] in [x["id"] for x in rows], f"{s} {rows}")
    s, r = answer(second["id"], NAME)
    check("NEG: the linked name still needs the key", s == 403, f"{s} {r}")
    s, r = answer(second["id"], NAME, key)
    check("POS: the person's key answers under the linked name", s == 200 and r["closed_by"] == PERSON, f"{s} {r}")
finally:
    conn.execute("DELETE FROM person_names WHERE person = %s", (PERSON,))
    deciders.revoke(conn, PERSON)
    conn.close()
    call("DELETE", purge)
    left = call("GET", purge)[1]
    check("cleanup: no question is left and the test person has no role",
          left == [] and PERSON not in call("GET", "/api/decision-makers")[1], str(left)[:200])
    print("\nRESULT: " + ("PASS" if not failed else f"FAIL ({failed})"))
sys.exit(1 if failed else 0)
