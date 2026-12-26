"""Post-deploy check: only a proven decision maker can answer a question that needs a decision (#140).

    python scripts/validate_decision_makers.py [profile] [app-url]

Requirements: a Databricks CLI profile (default dev-eastus2) that can reach the app AND owns the database, because
the role is granted there; run it from a checkout with the partyline venv. For a local app also set
PARTYLINE_PG_CONNINFO. Takes well under a minute.

Positive: a decision question is answered by option number with the right key, by REST and by CLI;
it shows under `waiting_on` for a decision maker; an ordinary question put to nobody shows for another agent.
Negative: the answer is refused for a seat without the role, without a key, with a wrong key, after the role is
revoked, and when an ordinary answer is given in a decision maker's name without its key; the key is never listed.
Prints PASS/FAIL per case and exits non-zero on any failure. It grants the role to the temporary seat
`zz_decider_a` and always removes it. The questions are addressed to that seat by name, so real decision makers
are not notified. Repo `zz/deciders-validate` is purged first and last; its `zz_` seats stay registered.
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
REPO, BOSS, AGENT = "zz/deciders-validate", "zz_decider_a", "zz_decider_b"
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


def ask(**change):
    s, r = call("POST", "/api/questions", {
        "agent_id": AGENT, "question": "validator: ship it?", "options": ["Yes", "No"], "detail": "Only a test",
        "recommendation": "Yes", "justification": "A test", "recipient": BOSS, "repo": REPO, "needs_decision": True, **change})
    if s != 200:
        check("a question can be asked", False, f"{s} {r}")
        raise SystemExit(1)
    return r["id"]


def answer(question, agent, key=None):
    return call("POST", f"/api/questions/{question}/answer", {"agent_id": agent, "choice": 1}, key)


def waiting_on(agent):
    return [r["id"] for r in call("GET", "/api/questions?" + urllib.parse.urlencode(
        {"state": "open", "waiting_on": agent, "repo": REPO}))[1]]


s, r = call("GET", "/api/decision-makers")
check("the decision-maker routes are deployed", s == 200 and isinstance(r, list), f"{s} {str(r)[:200]}")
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
    for seat in (BOSS, AGENT):
        s, r = call("POST", "/api/agents", {"agent_id": seat, "owner": "validate", "repo": REPO})
        check(f"fixture: register {seat}", s == 200, f"{s} {r}")
    key = deciders.grant(conn, BOSS)
    s, listed = call("GET", "/api/decision-makers")
    check("POS: the new decision maker is listed", BOSS in listed, str(listed))
    check("NEG: its key is not", key not in str(listed))

    decision = ask()
    check("POS: the decision waits on the decision maker", waiting_on(BOSS) == [decision])
    for name, seat, k in (("a seat without the role", AGENT, None), ("a seat without the role, using the key", AGENT, key),
                          ("the decision maker without its key", BOSS, None), ("a wrong key", BOSS, "pldk_wrong")):
        s, r = answer(decision, seat, k)
        check(f"NEG: refused: {name}", s == 403, f"{s} {r}")
    check("NEG: and it is still open", call("GET", f"/api/questions/{decision}")[1]["state"] == "open")
    s, r = answer(decision, BOSS, key)
    check("POS: the decision maker answers with an option", s == 200 and r["answer"] == "Yes", f"{s} {r}")

    by_cli = ask()
    env = {**os.environ, "PYTHONPATH": str(ROOT / "partyline-client"), "PARTYLINE_DECISION_KEY": key,
           **({"PARTYLINE_TOKEN": TOKEN} if TOKEN else {})}
    p = subprocess.run([sys.executable, "-m", "covasant_partyline.cli", "--url", URL, "question", "answer", str(by_cli),
                        "--choose", "2", "--agent-id", BOSS], capture_output=True, text=True, env=env, cwd=ROOT,
                       timeout=60, stdin=subprocess.DEVNULL)
    check("POS: the CLI answers with the key from its environment",
          p.returncode == 0 and json.loads(p.stdout)["answer"] == "No", p.stderr[-300:])

    plain = ask(needs_decision=False, recipient=None)
    check("NEG: my own question to anyone is not waiting on me", plain not in waiting_on(AGENT))
    check("POS: but it is waiting on the others", waiting_on(BOSS) == [plain])
    s, r = answer(plain, BOSS)
    check("NEG: an ordinary answer in a decision maker's name needs the key", s == 403, f"{s} {r}")

    last = ask()
    deciders.revoke(conn, BOSS)
    s, r = answer(last, BOSS, key)
    check("NEG: a revoked key is refused at once", s == 403, f"{s} {r}")
finally:
    deciders.revoke(conn, BOSS)
    conn.close()
    call("DELETE", purge)
    left = call("GET", purge)[1]
    check("cleanup: no question is left and the test seat has no role",
          left == [] and BOSS not in call("GET", "/api/decision-makers")[1], str(left)[:200])
    print("\nRESULT: " + ("PASS" if not failed else f"FAIL ({failed})"))
sys.exit(1 if failed else 0)
